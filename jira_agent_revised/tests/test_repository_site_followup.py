import json

from jira_agent_revised.repository import JiraRepository
from jira_agent_revised.schemas import StructuredFilters


def test_full_sentence_site_followup_resolves_one_customer(tmp_path):
    issues = [
        {
            'issueKey': 'J-1',
            'basicDetails': {
                'summary': '鹏炬工单',
                'testSite': 'G广东省深圳市 - P鹏炬',
            },
            'description': '',
        },
        {
            'issueKey': 'J-2',
            'basicDetails': {
                'summary': '深圳其他现场',
                'testSite': 'G广东省深圳市 - Y硬姐',
            },
            'description': '',
        },
        {
            'issueKey': 'J-3',
            'basicDetails': {
                'summary': '广东其他城市',
                'testSite': 'G广东省珠海市 - J嘉立创',
            },
            'description': '',
        },
    ]
    path = tmp_path / 'jira.json'
    path.write_text(json.dumps(issues, ensure_ascii=False), encoding='utf-8')
    repository = JiraRepository(path)

    query = '在上述检索中过滤出广东省深圳市鹏炬现场工单'
    assert repository.resolve_site_filter_value(query) == '深圳鹏炬'

    exact = repository.filter_documents(
        StructuredFilters(testSite=['广东省深圳市鹏炬'])
    )
    assert [item.metadata['issueKey'] for item in exact] == ['J-1']

    canonical = repository.filter_documents(
        StructuredFilters(testSite=['深圳鹏炬'])
    )
    assert [item.metadata['issueKey'] for item in canonical] == ['J-1']
