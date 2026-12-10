"""Frozen regression reference from 1a60a2d; loaded by the offline resolver checks."""

def contract(context, state, kind):
    """Only approved metadata, no AER values/IDs/hashes or raw parent text."""
    source = context['public']
    tokens = {}
    by_ref = {c['ref']: c for c in source['candidates']}
    for ref, record in context['mapping'].items():
        candidate = by_ref[ref]
        for period, key in ((True, 'period_refs'), (False, 'entity_refs')):
            values = [(f['column'], value) for f in record['scope']['filters']
                      if (f['column'] == 'invoice_month') == period for value in f['values']]
            for value, token in zip(values, candidate[key], strict=True):
                if value in tokens and tokens[value] != token:
                    raise ValueError('semantic_scope_token_changed')
                tokens[value] = token
    salt = str(uuid4())
    current = {f['column']: list(f['values']) for f in state['filters']}
    if state.get('chart_selection'):
        selected = set(state['chart_selection']['values'])
        if 'region' in current:
            selected.intersection_update(current['region'])
        current['region'] = sorted(selected)
    for column, values in current.items():
        for value in values:
            tokens.setdefault((column, value), 'v' + aer.digest([salt, column, value])[:10])
    question = source['question']
    for value in sorted({v for _, v in tokens if v}, key=len, reverse=True):
        refs = {ref for (_, v), ref in tokens.items() if v == value}
        question = re.sub(r'(?<![A-Za-z0-9_])' + re.escape(value) + r'(?![A-Za-z0-9_])',
            lambda _: '<' + next(iter(refs)) + '>' if len(refs) == 1 else '<ambiguous_scope>', question)
    recent = []
    for turn in source['recent']:
        candidate = by_ref[turn['candidate_ref']]
        recent.append({'ref': turn['ref'], 'intent': deepcopy(turn['intent']), 'target': {
            k: deepcopy(candidate[k]) for k in ('scope_ref', 'period', 'entity_refs', 'period_refs')}})
    public = {'metrics': deepcopy(source['metrics']), 'operations': OPERATIONS,
        'current': [{'column': column, 'refs': [tokens[(column, v)] for v in values]} for column, values in current.items()],
        'recent': recent, 'latest_allowed_intent': deepcopy(source['latest_allowed_intent']),
        'targets': {'current': 'current BI selection'}}
    if recent:
        public['targets'].update(previous='previous:<parent_ref>', difference='difference:<parent_ref>')
    if kind == 'cost':
        public['targets'].update(prior_month='previous calendar month value', month_difference='current minus previous calendar month')
    if source.get('explicit_question_metric_refs'):
        public['explicit_question_metric_refs'] = deepcopy(source['explicit_question_metric_refs'])
    tag = 'p' + aer.digest({'contract': CONTRACT, 'facts': public})[:10]
    public.update(catalog_ref=tag, plan_ref='<catalog_ref>/<metric_id>.<operation>/<target>', question=question)
    metrics = '|'.join(re.escape(m['id']) for m in public['metrics'])
    targets = ['current']
    if recent:
        parents = '(?:' + '|'.join(re.escape(t['ref']) for t in recent) + ')'
        targets += ['previous:' + parents, 'difference:' + parents]
    if kind == 'cost':
        targets += ['prior_month', 'month_difference']
    pattern = '^' + re.escape(tag) + '/(?:' + metrics + r')\.(?:value|table|rank|months)/(?:' + '|'.join(targets) + ')$'
    return {'public': public, 'pattern': pattern, 'hash': aer.digest(public)}
