"""已有建单场景使用的最小 Jira 元数据。"""


def create_metadata(project_key):
    fields = [{"id": "summary", "name": "概要", "type": "string", "required": True}]
    fields += [{"id": field_id, "required": False} for field_id in (
        "description", "priority", "assignee", "components", "customfield_10403", "customfield_10100",
    )]
    return {"project_key": project_key, "issuetypes": [
        {"id": str(index), "name": name, "fields": fields}
        for index, name in enumerate(["任务", "故障报告", "外部需求", "产品规划"], 1)
    ]}
