"""Manual operator library for ONE already-prepared proof session. No apply CLI.
The local receipt is an external operator prerequisite, not API/MCP attestation.
"""
from copy import copy
from datetime import datetime, timezone
import hashlib
from http.cookiejar import CookieJar, DefaultCookiePolicy
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler, HTTPCookieProcessor, Request
from uuid import UUID

API = Path(__file__).resolve().parents[1] / 'runtime/api'
sys.path.insert(0, str(API))
import scoped_comparison as scoped
from mcp_contract import build_pin, digest, encoded
from cost_context import POLICY, unit_cost_period_comparison

ORIGIN = 'http://localhost:65175'
EXPECTED_PIN = 'f248bee519470f8d71583f44d73b89709497811e2e62f734fd7f76a9d4e6b036'
WORKSPACE, USER = 'ws_alpha', 'user_alpha'
TOTAL_SECONDS, REQUEST_SECONDS, CLEANUP_SECONDS = 120, 45, 10
JOURNAL = 'comparison-trial.jsonl'
APP_COOKIES = {'twinbi_session', 'twinbi_csrf'}

class TrialRejected(Exception):
    """Fixed public reason only; never includes transport/credential/response text."""


def require(value, reason='scoped_trial_rejected'):
    if not value: raise TrialRejected(reason)


def uuid(value):
    try:
        require(type(value) is str and str(UUID(value)) == value)
        return value
    except (ValueError, TypeError, AttributeError):
        raise TrialRejected('invalid_resource_id') from None


def object_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate_json_key');result[key] = value
    return result


def private_fd(path, directory=False):
    """Open exact owner-only inode, without following leaf symlinks."""
    path = Path(path)
    before = path.lstat()
    require(stat.S_ISDIR(before.st_mode) if directory else stat.S_ISREG(before.st_mode))
    require(before.st_uid == os.getuid() and stat.S_IMODE(before.st_mode) == (0o700 if directory else 0o600))
    require(directory or before.st_nlink == 1)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else 0))
    try:
        after = os.fstat(fd)
        require((before.st_dev,before.st_ino) == (after.st_dev,after.st_ino))
        require(after.st_uid == os.getuid() and stat.S_IMODE(after.st_mode) == (0o700 if directory else 0o600))
        require(directory or after.st_nlink == 1)
        return fd
    except BaseException:
        os.close(fd);raise


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs): raise TrialRejected('redirect_forbidden')


class AppCookiePolicy(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return cookie.name in APP_COOKIES and super().set_ok(cookie, request)

    def return_ok(self, cookie, request):
        return cookie.name in APP_COOKIES and super().return_ok(cookie, request)


class ScopedTrial:
    def __init__(self, *, session_id, dashboard_id, dataset_id, source_id, state_revision,
                 api_container_id, receipt_path, journal_dir, cookies, csrf, idempotency_key):
        self.session = uuid(session_id);self.dataset = uuid(dataset_id);self.source = uuid(source_id)
        self.key = uuid(idempotency_key)
        require(type(dashboard_id) is int and 0 < dashboard_id < 2**63)
        require(type(state_revision) is int and state_revision > 0)
        require(re.fullmatch('[0-9a-f]{64}',api_container_id) is not None)
        self.dashboard,self.revision,self.container = dashboard_id,state_revision,api_container_id
        require(type(csrf) is str and re.fullmatch('[A-Za-z0-9_-]{43}',csrf) is not None)
        require(isinstance(cookies,CookieJar))
        jar=CookieJar(policy=AppCookiePolicy());seen={}
        for cookie in cookies:
            if cookie.name not in APP_COOKIES:continue
            require(cookie.name not in seen)
            require(cookie.domain == 'localhost.local' and not cookie.domain_specified and not cookie.domain_initial_dot)
            require(cookie.path == '/' and not cookie.is_expired() and not cookie.secure and not cookie.port_specified)
            require(type(cookie.value) is str and '\r' not in cookie.value and '\n' not in cookie.value)
            seen[cookie.name]=cookie.value;jar.set_cookie(copy(cookie))
        require(set(seen)=={'twinbi_session','twinbi_csrf'} and seen['twinbi_csrf']==csrf)
        require(re.fullmatch(re.escape(self.session)+r'\.[A-Za-z0-9_-]{43}',seen['twinbi_session']) is not None)
        self.csrf=csrf
        self.opener=build_opener(ProxyHandler({}),NoRedirect(),HTTPCookieProcessor(jar))
        self.receipt=Path(receipt_path);self.directory=Path(journal_dir)
        self.base=f'/api/workspaces/{WORKSPACE}/sessions/{self.session}/dashboards/{self.dashboard}'
        self.known=None;self.cancelled=False;self.fd=None;self.dirfd=None;self.advances=0

    def _record(self, event, **metadata):
        require(self.fd is not None)
        line=(encoded({'event':event,**metadata})+'\n').encode()
        offset=0
        while offset < len(line):
            written=os.write(self.fd,line[offset:]);require(written>0);offset+=written
        os.fsync(self.fd)

    def _reserve(self):
        self.dirfd=private_fd(self.directory,directory=True)
        self.fd=os.open(JOURNAL,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=self.dirfd)
        opened=os.fstat(self.fd)
        require(opened.st_uid==os.getuid() and stat.S_IMODE(opened.st_mode)==0o600 and opened.st_nlink==1)
        self.inode=(opened.st_dev,opened.st_ino)
        self.dir_inode=(os.fstat(self.dirfd).st_dev,os.fstat(self.dirfd).st_ino)
        self._record('reserved',request_hash=digest(self._body()))
        os.fsync(self.dirfd)  # Persist the O_EXCL directory entry before any POST.

    def _journal_identity(self):
        directory=self.directory.lstat();journal=os.stat(JOURNAL,dir_fd=self.dirfd,follow_symlinks=False)
        require((directory.st_dev,directory.st_ino)==self.dir_inode)
        require((journal.st_dev,journal.st_ino)==self.inode and journal.st_nlink==1)
        require(stat.S_ISREG(journal.st_mode) and journal.st_uid==os.getuid() and stat.S_IMODE(journal.st_mode)==0o600)
        require(stat.S_ISDIR(directory.st_mode) and directory.st_uid==os.getuid() and stat.S_IMODE(directory.st_mode)==0o700)

    def _attest(self):
        require(build_pin()==EXPECTED_PIN,'candidate_source_pin_changed')
        parent=private_fd(self.receipt.parent,directory=True);os.close(parent)
        fd=private_fd(self.receipt)
        try:
            with os.fdopen(fd,'rb') as stream:
                raw=stream.read(128*1024+1);require(len(raw)<=128*1024)
            receipt=json.loads(raw,object_pairs_hook=object_pairs)
        except (ValueError,TypeError,UnicodeError): raise TrialRejected('invalid_external_receipt') from None
        fields={'kind','captured_at','expires_at','origin','api_container_id','api_image_id','build_pin','api_files',
            'workspace_id','user_id','session_id','dashboard_id','dataset_id','source_id','company_id','mapping_id','reader'}
        require(set(receipt)==fields and receipt['kind']=='operator_runtime_hash_receipt_v1')
        captured=datetime.fromisoformat(receipt['captured_at']);expires=datetime.fromisoformat(receipt['expires_at'])
        require(captured.tzinfo and expires.tzinfo and captured <= datetime.now(timezone.utc) < expires)
        require(0 < (expires-captured).total_seconds() <= 300)
        files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(API.glob('*.py'))}
        files['requirements.lock']=hashlib.sha256((API/'requirements.lock').read_bytes()).hexdigest()
        require(receipt['api_files']==files and digest(files)==receipt['build_pin']==EXPECTED_PIN)
        require(receipt['origin']==ORIGIN and receipt['api_container_id']==self.container)
        require(type(receipt['api_image_id']) is str and re.fullmatch('sha256:[0-9a-f]{64}',receipt['api_image_id']) is not None)
        require(receipt['workspace_id']==WORKSPACE and receipt['user_id']==USER and receipt['session_id']==self.session)
        require(type(receipt['dashboard_id']) is int and receipt['dashboard_id']==self.dashboard)
        require(receipt['dataset_id']==self.dataset and receipt['source_id']==self.source)
        require(type(receipt['company_id']) is int and receipt['company_id']==1)
        require(receipt['mapping_id']=='invoiced_product_cost_v1' and receipt['reader']=='odoo_cost_analytics')

    def _body(self):
        return {'dataset_id':self.dataset,'expected_state_revision':self.revision,'idempotency_key':self.key}

    def _wire(self, method, path, body=None):
        allowed={( 'GET',self.base+'/state'),('POST',self.base+'/comparison-draft-runs')}
        if self.known:
            for action in ('advance','cancel'):allowed.add(('POST',self.base+'/graph-runs/'+self.known['run_id']+'/'+action))
        require((method,path) in allowed,'endpoint_forbidden')
        remaining=self.deadline-time.monotonic();require(remaining>0,'trial_deadline')
        headers={'Accept':'application/json','Origin':ORIGIN}
        data=None
        if method=='POST':
            self._journal_identity()
            headers.update({'Content-Type':'application/json','X-TwinBI-CSRF':self.csrf})
            data=encoded(body).encode()
        request=Request(ORIGIN+path,data=data,headers=headers,method=method)
        try:
            with self.opener.open(request,timeout=min(8 if path.endswith('/cancel') else REQUEST_SECONDS,remaining)) as response:
                require(response.status==200 and response.geturl()==ORIGIN+path,'unexpected_http_response')
                raw=response.read(1024*1024+1);require(len(raw)<=1024*1024,'response_budget')
                require(time.monotonic()<self.deadline,'trial_deadline')
                result=json.loads(raw,object_pairs_hook=object_pairs)
                require(time.monotonic()<self.deadline,'trial_deadline')
                return result
        except Exception:
            raise TrialRejected('http_outcome_uncertain') from None

    def _state(self, state):
        require(type(state["superset_dashboard_id"]) is int and type(state["normalization_version"]) is int)
        require(state['workspace_id']==WORKSPACE and state['session_id']==self.session and state['superset_dashboard_id']==self.dashboard)
        require(type(state['revision']) is int and state['revision']==self.revision and state['normalization_version']==3)
        require(state['chart_selection'] is None and state['active_tabs']==['TAB-cost-profit'])
        require(len(state['filters'])==2 and {f['column']:f['values'] for f in state['filters']}=={'product':['A'],'invoice_month':['2026-02-01']})
        observed=datetime.fromisoformat(state['observed_at'])
        require(observed.tzinfo and 0 <= (datetime.now(timezone.utc)-observed).total_seconds() <= 300)
        require(type(state['superset_filter_state_key']) is str and 1<=len(state['superset_filter_state_key'])<=256)

    def _run(self, run, state, initial=False):
        # Ownership is checked before remembering an ID eligible for cancellation.
        saved=run['scope_json']['dashboard']
        require(type(run["superset_dashboard_id"]) is int and type(saved["dashboard_id"]) is int)
        require(run['workspace_id']==saved['workspace_id']==WORKSPACE and saved['user_id']==USER)
        require(run['session_id']==saved['session_id']==self.session)
        require(run['superset_dashboard_id']==saved['dashboard_id']==self.dashboard)
        require(run['scope_json']['dataset_id']==saved['dataset_id']==self.dataset)
        require(run['scope_json']['source_id']==saved['binding']['source_id']==self.source)
        approval=run['scope_json']['approval']
        require(approval['principal']=='odoo_cost_analytics' and approval['mapping_id']=='invoiced_product_cost_v1')
        require(approval['policy']==POLICY and approval['host']=='odoo-cost-db' and approval['hostaddr']=='172.20.0.2')
        require(type(approval['port']) is int and approval['port']==5432 and approval['sslmode']=='disable')
        uuid(run['run_id']);require(type(run['revision']) is int and run['revision']>0)
        if self.known: require(run['run_id']==self.known['run_id'])
        require(run['status_basis']=='persisted' and run['status'] in {'running','succeeded'})
        require(run['idempotency_key']==self.key and run['scope_json']['state']==state)
        scoped.validate(run,live=False);scoped.validate_capture(run['scope_json']['comparison_binding']['snapshot'])
        require(run['scope_json']['comparison_binding']['snapshot']['build_pin']==EXPECTED_PIN)
        require(type(run['tool_calls']) is int and 0<=run['tool_calls']<=2)
        require(run['budget']['tool_calls']==run['tool_calls'] and run['budget']['model_called'] is False)
        require(run['graph_json']==scoped.fixed_graph() and run['graph_hash']==digest(scoped.fixed_graph()))
        if run['status']=='succeeded':
            refs=scoped.draft_references(run)
            require(run['draft_references']==refs and len(refs['references'])==2)
            require([r['period'] for r in refs['references']]==['2026-01-01','2026-02-01'])
            require(run['tool_calls']==2)
            nodes={n['node_id']:n for n in run['nodes']}
            native=nodes['summary']['output_json'];compare=nodes['compare']['output_json']
            require(compare['result']==unit_cost_period_comparison(native['input'],native['result'],state))
            require(compare['evidence']['source_id']==self.source and compare['evidence']['dataset_id']==self.dataset)
            require(compare['evidence']['analysis_state']==state and compare['evidence']['policy']==POLICY)
            queried=datetime.fromisoformat(compare['evidence']['queried_at'])
            derived=datetime.fromisoformat(compare['evidence']['derived_at'])
            require(queried.tzinfo and derived.tzinfo and datetime.fromisoformat(state['observed_at']) <= queried <= derived <= datetime.now(timezone.utc))
        if initial: require(run['tool_calls']==0 and run['status']=='running','preexisting_run_requires_manual_review')
        self.known=run
        return run

    def _cancel(self):
        if self.cancelled or not self.known or self.known.get('status')!='running':return
        self.deadline=self.cleanup_deadline
        if time.monotonic()>=self.deadline:
            self._record('cancel_not_attempted_deadline');return
        self.cancelled=True
        self._record('cancel_intent',run_id=self.known['run_id'])
        try:
            if time.monotonic()>=self.deadline:
                self._record('cancel_not_attempted_deadline');return
            response=self._wire('POST',self.base+'/graph-runs/'+self.known['run_id']+'/cancel',{'expected_revision':self.known['revision']})
            require(response['run_id']==self.known['run_id'] and response['status']=='cancelled')
            require(response['session_id']==self.session and response['workspace_id']==WORKSPACE and response['superset_dashboard_id']==self.dashboard)
            self._record('cancel_response_received')
        except Exception:self._record('cancel_outcome_uncertain')

    def execute(self):
        self.cleanup_deadline=time.monotonic()+TOTAL_SECONDS
        self.deadline=self.cleanup_deadline-CLEANUP_SECONDS
        try:
            self._reserve();self._attest()
            state=self._wire('GET',self.base+'/state');self._state(state)
            self._record('start_intent')
            run=self._run(self._wire('POST',self.base+'/comparison-draft-runs',self._body()),state,initial=True)
            for _ in range(2):
                if run['status']=='succeeded':break
                self.advances+=1
                self._record('advance_intent',number=self.advances,run_id=run['run_id'])
                run=self._run(self._wire('POST',self.base+'/graph-runs/'+run['run_id']+'/advance',{'expected_revision':run['revision']}),state)
            require(run['status']=='succeeded','bounded_trial_not_finished')
            require(time.monotonic()<self.deadline,'trial_deadline')
            self._record('finished',run_id=run['run_id'])
            comparison=next(n for n in run['nodes'] if n['node_id']=='compare')['output_json']['result']
            return {'workflow_status':'succeeded','comparison_status':comparison['status'],
                'comparison':comparison,'draft_references':run['draft_references']}
        except Exception:
            if self.fd is not None:
                try:self._cancel();self._record('stopped_requires_manual_review')
                except Exception:pass
            raise TrialRejected('scoped_trial_stopped_no_retry') from None
        finally:
            if self.fd is not None:os.close(self.fd);self.fd=None
            if self.dirfd is not None:os.close(self.dirfd);self.dirfd=None


if __name__=='__main__': raise SystemExit('Library only: no automatic application or runtime calls.')
