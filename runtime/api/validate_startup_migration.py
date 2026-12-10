"""Migration startup controls with literal SQL, fake connections and one DB-free child."""
import ast
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
source = ast.parse((ROOT/'app.py').read_bytes())


def literal(path, name):
    tree = ast.parse(path.read_bytes())
    node = next(node for node in tree.body if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets))
    return ast.literal_eval(node.value)


class Connection:
    def __init__(self, fail_at=None, commit_error=False):
        self.calls = []
        self.fail_at, self.commit_error = fail_at, commit_error
        self.committed = self.rolled_back = self.closed = False

    def __enter__(self):
        return self

    def execute(self, statement, arguments=None):
        self.calls.append((statement, arguments))
        if len(self.calls) == self.fail_at:
            raise OSError('PRIVATE-SQL-FAILURE')

    def __exit__(self, error_type, error, trace):
        self.closed = True
        if error_type:
            self.rolled_back = True
        elif self.commit_error:
            raise OSError('PRIVATE-COMMIT-ACK-UNKNOWN')
        else:
            self.committed = True


def checks():
    function = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == 'migrate')
    env = {'MCP_MIGRATIONS': literal(ROOT/'mcp_functions.py', 'MIGRATIONS'),
        'GRAPH_MIGRATIONS': literal(ROOT/'workflow_store.py', 'MIGRATIONS'),
        'FIXTURE_IDENTITIES': literal(ROOT/'app.py', 'FIXTURE_IDENTITIES')}
    for name in ('workflow_chat', 'analysis_evidence', 'evidence_retrieval'):
        env[name] = SimpleNamespace(MIGRATIONS=literal(ROOT/(name+'.py'), 'MIGRATIONS'))
    exec(compile(ast.Module(body=[function], type_ignores=[]), '<actual migrate body>', 'exec'), env)
    success = Connection()
    env['connect'] = MagicMock(return_value=success)
    env['migrate']()
    env['connect'].assert_called_once_with()
    assert success.committed and success.closed and not success.rolled_back
    assert [call[0] for call in success.calls[:2]] == [
        "SET LOCAL statement_timeout = '5s'", "SET LOCAL lock_timeout = '500ms'"]
    marker = success.calls[-1][0]
    assert marker.startswith('INSERT INTO schema_migrations')
    assert [int(value) for value in re.findall(r'\((\d+)\)', marker)] == list(range(1, 22))
    assert any('CREATE TABLE IF NOT EXISTS analytical_evidence' in sql for sql, _ in success.calls)
    assert any('CREATE TABLE IF NOT EXISTS chat_evidence_turns' in sql for sql, _ in success.calls)
    for fail_at in (3, len(success.calls)):
        failed = Connection(fail_at=fail_at)
        env['connect'] = MagicMock(return_value=failed)
        try:
            env['migrate']()
        except OSError:
            pass
        else:
            raise AssertionError('migration SQL failure accepted')
        assert failed.rolled_back and failed.closed and not failed.committed
        env['connect'].assert_called_once_with()
    unknown = Connection(commit_error=True)
    env['connect'] = MagicMock(return_value=unknown)
    try:
        env['migrate']()
    except OSError:
        pass
    else:
        raise AssertionError('commit acknowledgement failure accepted')
    assert unknown.closed and not unknown.committed and not unknown.rolled_back

    lifespan = next(node for node in source.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'lifespan')
    module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), lifespan], type_ignores=[])
    run = MagicMock(return_value=subprocess.CompletedProcess([], 0))
    namespace = {'asynccontextmanager': asynccontextmanager, 'urlsplit': urlsplit,
        'os': SimpleNamespace(environ={'TWINBI_PUBLIC_ORIGIN':'http://localhost:5173'}, path=os.path),
        'session_secret': MagicMock(), 'sys': sys, '__file__': str(ROOT/'app.py'),
        'subprocess': SimpleNamespace(run=run, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError)}
    exec(compile(ast.fix_missing_locations(module), '<actual startup body>', 'exec'), namespace)
    async def startup():
        async with namespace['lifespan'](None):
            return 'ready'
    assert asyncio.run(startup()) == 'ready'
    run.assert_called_once_with([sys.executable, '-c', 'from app import migrate; migrate()'],
        cwd=str(ROOT), check=True, timeout=60,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for error in (subprocess.TimeoutExpired(['PRIVATE-COMMAND'], 60, output=b'PRIVATE-STDOUT', stderr=b'PRIVATE-STDERR'),
            subprocess.CalledProcessError(1, ['PRIVATE-COMMAND'], output=b'PRIVATE-STDOUT', stderr=b'PRIVATE-STDERR'),
            OSError('PRIVATE-OS-ERROR')):
        run.reset_mock()
        run.side_effect = error
        try:
            asyncio.run(startup())
        except RuntimeError as failure:
            assert str(failure) == 'startup migration failed; database outcome requires verification'
            assert 'PRIVATE-' not in str(failure) and failure.__suppress_context__
        else:
            raise AssertionError('startup failure accepted')
        assert run.call_count == 1

    # Exercise stdlib timeout kill+wait on a harmless child, never importing app or opening a DB.
    try:
        subprocess.run([sys.executable, '-c', 'import os,time; print(os.getpid(),flush=True); time.sleep(30)'],
            timeout=0.5, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={})
    except subprocess.TimeoutExpired as failure:
        pid = int(failure.stdout.strip())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError('timed out child still exists')
    else:
        raise AssertionError('harmless child did not time out')
    print('Migration fake transaction/SQL limits/20+21 markers/rollback/unknown commit/one worker/quiet failure/DB-free child timeout: PASS')


if __name__ == '__main__':
    checks()
