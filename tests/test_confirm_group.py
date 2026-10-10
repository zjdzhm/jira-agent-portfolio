"""测试「信息待确认」自动拉群逻辑（jira_worker 的 confirm group 部分）"""

import json
from unittest.mock import MagicMock, patch

from src.config import BotConfig
from src.services.jira_worker import JiraWorker


def _make_worker(**config_overrides):
    """构造一个未建连的 JiraWorker，替换共享服务为 mock"""
    config = BotConfig.from_env()
    for k, v in config_overrides.items():
        setattr(config, k, v)
    w = JiraWorker(config)
    w._redis = MagicMock()
    w._feishu = MagicMock()
    w._jira = MagicMock()
    w._user_mapper = MagicMock()
    return w


def _issue():
    return {
        "key": "SMTAOITS-5689",
        "fields": {
            "summary": "JIRA 飞书机器人测试",
            "issuetype": {"name": "外部需求"},
            "customfield_10704": {
                "name": "hejie", "emailAddress": "hejie@sailyond.com",
            },
            "customfield_10706": "duankaili",
            "assignee": {
                "name": "cuihan", "emailAddress": "cuihan@sailyond.com",
            },
            "reporter": {
                "name": "wukangle", "emailAddress": "wukangle@sailyond.com",
            },
        },
    }


class TestCollectConfirmMembers:
    """测试成员收集与邮箱解析"""

    def test_members_and_ext_business_prefix(self):
        """应解析出商务/外部商务(前缀拼邮箱)/经办/报告/评论人"""
        w = _make_worker()

        def _oid(email):
            # 用邮箱前缀作为 open_id 便于断言
            return "ou_" + email.split("@")[0]

        w._user_mapper.get_feishu_open_id.side_effect = _oid

        comment = {
            "body": "这里信息待确认，需要补充",
            "author": {"emailAddress": "yangqingyu@sailyond.com"},
        }
        open_ids, missing = w._collect_confirm_members(_issue(), comment)

        # 商务 hejie + 外部商务 duankaili@sailyond.com + 经办 cuihan
        # + 报告 wukangle + 评论人 yangqingyu
        assert "ou_hejie" in open_ids
        assert "ou_duankaili" in open_ids      # 外部商务前缀拼邮箱成功
        assert "ou_cuihan" in open_ids
        assert "ou_wukangle" in open_ids
        assert "ou_yangqingyu" in open_ids
        assert not missing
        # 去重：5 个不同成员
        assert len(open_ids) == 5

    def test_ext_business_already_email(self):
        """外部商务已是完整邮箱则直接使用"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        issue = _issue()
        issue["fields"]["customfield_10706"] = "fae@sailyond.com"
        comment = {
            "body": "信息待确认",
            "author": {"emailAddress": "a@sailyond.com"},
        }
        open_ids, _ = w._collect_confirm_members(issue, comment)
        assert "ou_fae" in open_ids

    def test_missing_when_unresolvable(self):
        """邮箱解析不到飞书 open_id 时记入缺失名单，但不中断"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.return_value = None  # 全部解析失败
        comment = {
            "body": "信息待确认",
            "author": {"emailAddress": "a@sailyond.com"},
        }
        open_ids, missing = w._collect_confirm_members(_issue(), comment)
        assert open_ids == []
        # 商务/外部商务/经办/报告/评论人全部缺失
        assert len(missing) >= 5

    def test_mentioned_users_included(self):
        """评论中 @ 的人应被解析加入"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        # @ duankaili 反查 Jira 用户
        w._jira.find_user.return_value = [
            {"emailAddress": "duankaili@sailyond.com"},
        ]
        comment = {
            "body": "信息待确认，@duankaili 请确认",
            "author": {"emailAddress": "a@sailyond.com"},
        }
        open_ids, missing = w._collect_confirm_members(_issue(), comment)
        assert "ou_duankaili" in open_ids
        w._jira.find_user.assert_called_with("duankaili")

    def test_mentioned_users_jira_wiki_format(self):
        """Jira 评论的 @ 存储格式 [~username] 应被解析"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        w._jira.find_user.return_value = [
            {"emailAddress": "zhangxiaojian@sailyond.com"},
        ]
        comment = {
            "body": "信息待确认 [~zhangxiaojian] 请确认",
            "author": {"emailAddress": "a@sailyond.com"},
        }
        open_ids, _ = w._collect_confirm_members(_issue(), comment)
        assert "ou_zhangxiaojian" in open_ids
        w._jira.find_user.assert_called_with("zhangxiaojian")

    def test_dedup_same_open_id(self):
        """同一人（如评论人也@了自己）不重复加入"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        comment = {
            "body": "信息待确认 @hejie",
            "author": {"emailAddress": "hejie@sailyond.com"},
        }
        # 商务=hejie（already in 10704），评论人=hejie，且 @ hejie
        w._jira.find_user.return_value = [
            {"emailAddress": "hejie@sailyond.com"},
        ]
        open_ids, _ = w._collect_confirm_members(_issue(), comment)
        assert open_ids.count("ou_hejie") == 1


class TestNotifyAssignee:
    """测试经办人变更私信通知（_notify_assignee）"""

    def test_success_uses_issue_fields(self):
        """主路径：用标准 REST issue_fields（无需 userName），发完整卡片"""
        w = _make_worker(jira_url="https://jira.sailyond.com")
        w._jira.find_user.return_value = [
            {"name": "cuihan", "emailAddress": "cuihan@sailyond.com"},
        ]
        w._user_mapper.get_feishu_open_id.return_value = "ou_cuihan"
        w._jira.get_issue_fields.return_value = {
            "summary": "JIRA 飞书机器人测试",
            "status": {"name": "进行中"},
            "priority": {"name": "Medium"},
            "reporter": {"displayName": "吴康乐"},
        }

        w._notify_assignee("SMTAOITS-5689", "cuihan")

        # 走标准 REST，不再依赖需要 userName 的插件接口
        w._jira.get_issue_fields.assert_called_once_with("SMTAOITS-5689")
        w._jira.get_issue.assert_not_called()
        w._feishu.send_card.assert_called_once()
        assert w._feishu.send_card.call_args.args[0] == "ou_cuihan"
        # 主卡片「在 Jira 中打开」应带正确的 browse 链接（self 注入）
        card = str(w._feishu.send_card.call_args.args[1])
        assert "browse/SMTAOITS-5689" in card
        assert "https://jira.sailyond.com/browse/SMTAOITS-5689" in card

    def test_fallback_simple_card_when_get_issue_fails(self):
        """get_issue_fields 失败（如 REST 异常）时：降级卡片，issue_key 链接到 Jira"""
        w = _make_worker()
        w._jira.find_user.return_value = [
            {"name": "cuihan", "emailAddress": "cuihan@sailyond.com"},
        ]
        w._user_mapper.get_feishu_open_id.return_value = "ou_cuihan"
        w._jira.get_issue_fields.side_effect = RuntimeError(
            "Failed to get fields",
        )

        w._notify_assignee("SMTAOITS-5689", "cuihan")

        w._feishu.send_card.assert_called_once()
        card = str(w._feishu.send_card.call_args.args[1])
        # 只有 key 时链接文本为 issue_key，且指向 Jira
        assert "SMTAOITS-5689" in card
        assert "browse/SMTAOITS-5689" in card
        # 未发纯文本兜底
        w._feishu.send_text.assert_not_called()


class TestConfirmGroupFlow:
    """测试触发条件与建群/补拉流程"""

    def test_ignored_when_disabled(self):
        """开关关闭时不处理"""
        w = _make_worker(confirm_group_enabled=False)
        w._maybe_handle_confirm_group(_issue(), {"body": "信息待确认"})
        w._feishu.create_chat.assert_not_called()

    def test_ignored_without_keyword(self):
        """评论不含触发词不处理"""
        w = _make_worker()
        w._maybe_handle_confirm_group(_issue(), {"body": "正常评论"})
        w._feishu.create_chat.assert_not_called()

    def test_ignored_wrong_issuetype(self):
        """非「外部需求」类型不处理"""
        w = _make_worker(confirm_group_issuetype="外部需求")
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        issue = _issue()
        issue["fields"]["issuetype"] = {"name": "Bug"}
        w._maybe_handle_confirm_group(issue, {"body": "信息待确认"})
        w._feishu.create_chat.assert_not_called()

    def test_create_group_and_record(self):
        """首次触发：建群 + 写 Redis 记录 + 发说明卡片"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        w._redis.get.return_value = None
        w._feishu.create_chat.return_value = "oc_confirm_123"
        # 建群后核验：全部成员实际进群
        all_ids = ["ou_hejie", "ou_duankaili", "ou_cuihan", "ou_wukangle", "ou_a"]
        w._feishu.get_chat_members.return_value = all_ids

        w._maybe_handle_confirm_group(
            _issue(), {"body": "信息待确认", "author": {"emailAddress": "a@sailyond.com"}},
        )

        w._feishu.create_chat.assert_called_once()
        # 群名格式：前缀】+key+空格+标题
        name = w._feishu.create_chat.call_args.kwargs["name"]
        assert name.startswith("【Jira需求待确认】")
        assert "SMTAOITS-5689" in name
        assert "JIRA 飞书机器人测试" in name
        # Redis 记录写入（members 为实际群成员）
        w._redis.setex.assert_called_once()
        key = w._redis.setex.call_args.args[0]
        assert key == "confirm.group:SMTAOITS-5689"
        record = json.loads(w._redis.setex.call_args.args[2])
        assert record["members"] == all_ids
        # 发说明
        assert w._feishu.send_card.called

    def test_create_group_excludes_invisible_users(self):
        """建群因「应用不可见」用户失败时，剔除后重建并提示人工"""
        from src.feishu_client import FeishuClientError

        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        w._redis.get.return_value = None
        w._redis.hgetall.return_value = {}          # open_id 无名字映射
        w._feishu.get_user_by_open_id.return_value = None
        w._feishu.get_chat_members.return_value = [
            "ou_hejie", "ou_duankaili", "ou_cuihan", "ou_wukangle",
        ]

        # 含 ou_a 时建群失败（飞书 232043），剔除后成功
        def _create(name, user_ids, **kwargs):
            if "ou_a" in user_ids:
                raise FeishuClientError(
                    "Create chat failed: code=232043 msg=Your request contains "
                    "unavailable ids, ext=bot is invisible to user ids: [ou_a]"
                )
            return "oc_ok"

        w._feishu.create_chat.side_effect = _create
        w._maybe_handle_confirm_group(
            _issue(), {"body": "信息待确认", "author": {"emailAddress": "a@sailyond.com"}},
        )

        # 尝试两次建群，第二次剔除 ou_a
        assert w._feishu.create_chat.call_count == 2
        second = w._feishu.create_chat.call_args_list[1]
        assert "ou_a" not in second.kwargs["user_ids"]
        # 说明卡片提示 ou_a 未能自动加入
        brief = str(w._feishu.send_card.call_args.args[1])
        assert "成员(ou_a)" in brief
        # record 只记录实际进群的成员
        record = json.loads(w._redis.setex.call_args.args[2])
        assert "ou_a" not in record["members"]

    def test_create_group_verifies_actual_members(self):
        """建群成功后以实际群成员为准，实际不在的记入缺失"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        w._redis.get.return_value = None
        w._redis.hgetall.return_value = {}
        w._feishu.get_user_by_open_id.return_value = None
        w._feishu.create_chat.return_value = "oc_ok"
        # 实际进群 4 人，ou_a 不在
        w._feishu.get_chat_members.return_value = [
            "ou_hejie", "ou_duankaili", "ou_cuihan", "ou_wukangle",
        ]

        w._maybe_handle_confirm_group(
            _issue(), {"body": "信息待确认", "author": {"emailAddress": "a@sailyond.com"}},
        )

        record = json.loads(w._redis.setex.call_args.args[2])
        assert record["members"] == [
            "ou_hejie", "ou_duankaili", "ou_cuihan", "ou_wukangle",
        ]
        assert "成员(ou_a)" in str(w._feishu.send_card.call_args.args[1])

    def _existing_group_4(self):
        """已有群记录：4 个成员"""
        return json.dumps({
            "chat_id": "oc_existing",
            "members": ["ou_hejie", "ou_cuihan", "ou_wukangle", "ou_duankaili"],
        })

    def test_existing_group_add_new_members(self):
        """已有群：只补拉新成员，不重建"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        w._feishu.add_chat_members.return_value = []  # 全部成功
        # 已有记录，包含 hejie，不含 yangqingyu
        w._redis.get.return_value = self._existing_group_4()
        # 实际群成员与记录一致
        w._feishu.get_chat_members.return_value = [
            "ou_hejie", "ou_cuihan", "ou_wukangle", "ou_duankaili",
        ]

        w._maybe_handle_confirm_group(
            _issue(), {"body": "信息待确认", "author": {"emailAddress": "yangqingyu@sailyond.com"}},
        )

        w._feishu.create_chat.assert_not_called()  # 不新建
        w._feishu.add_chat_members.assert_called_once()
        args = w._feishu.add_chat_members.call_args.args
        assert args[0] == "oc_existing"
        assert args[1] == ["ou_yangqingyu"]  # 只补新人
        # 新评论以卡片同步到群（Markdown 渲染）
        w._feishu.send_card.assert_called_once()
        assert w._feishu.send_card.call_args.args[0] == "oc_existing"
        # 成功的成员记录进 Redis
        record = json.loads(w._redis.setex.call_args.args[2])
        assert "ou_yangqingyu" in record["members"]

    def test_existing_group_readds_member_who_left(self):
        """退群的成员再触发时被重新拉回（以实际群成员为准）"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        w._feishu.add_chat_members.return_value = []  # 全部成功
        w._redis.get.return_value = self._existing_group_4()
        # 实际群成员只有 3 人：ou_wukangle（用户）已退群
        w._feishu.get_chat_members.return_value = [
            "ou_hejie", "ou_cuihan", "ou_duankaili",
        ]

        # 退群的吴康乐发来新的「信息待确认」评论
        w._maybe_handle_confirm_group(
            _issue(), {"body": "信息待确认", "author": {"emailAddress": "wukangle@sailyond.com"}},
        )

        # 重新把退群的 ou_wukangle 拉回
        args = w._feishu.add_chat_members.call_args.args
        assert args[0] == "oc_existing"
        assert "ou_wukangle" in args[1]
        # record 与实际群成员对齐
        record = json.loads(w._redis.setex.call_args.args[2])
        assert record["members"] == [
            "ou_hejie", "ou_cuihan", "ou_duankaili", "ou_wukangle",
        ]

    def test_existing_group_add_failed_member_flagged(self):
        """拉人失败（如无协作权限）的成员必须记入缺失提示，不进 record"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        # 新成员 ou_yangqingyu 拉入失败（飞书返回失败列表）
        w._feishu.add_chat_members.return_value = ["ou_yangqingyu"]
        # open_id → 名字解析
        w._redis.hgetall.return_value = {
            b"name": b"Zhang San", b"email": b"zs@sailyond.com",
        }
        w._redis.get.return_value = self._existing_group_4()
        w._feishu.get_chat_members.return_value = [
            "ou_hejie", "ou_cuihan", "ou_wukangle", "ou_duankaili",
        ]

        w._maybe_handle_confirm_group(
            _issue(), {"body": "信息待确认", "author": {"emailAddress": "yangqingyu@sailyond.com"}},
        )

        # 不新建群，仍尝试拉人
        w._feishu.create_chat.assert_not_called()
        w._feishu.add_chat_members.assert_called_once()
        # 失败者不写入 record
        record = json.loads(w._redis.setex.call_args.args[2])
        assert "ou_yangqingyu" not in record["members"]
        # 群消息必须提示人工拉入（含可读名字）
        card = str(w._feishu.send_card.call_args.args[1])
        assert "未能自动加入" in card
        assert "Zhang San(zs@sailyond.com)" in card
        # 消息不得误报新增成功
        assert "新增成员 1 人" not in card

    def test_existing_group_batch_failure_retry_individual(self):
        """批量拉人全或无失败（列表含不可见用户 232024）时，
        逐个重试：可拉回的拉回，不可见的记入缺失提示"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        w._redis.get.return_value = self._existing_group_4()
        # 实际成员 4 人（ou_wukangle 未退群时）—— 不对，此处场景：
        # 吴康乐退群（不在实际成员），评论人 yangqingyu 是新成员，
        # 且 ou_yangqingyu 不可见
        w._feishu.get_chat_members.return_value = [
            "ou_hejie", "ou_cuihan", "ou_duankaili",
        ]
        # 批量调用（>1 个 id）抛 232024；逐个调用：
        # ou_wukangle 成功，ou_yangqingyu 抛 232024（不可见）
        def _add(chat_id, ids):
            if len(ids) > 1:
                raise RuntimeError("code=232024 no visibility")
            if ids[0] == "ou_yangqingyu":
                raise RuntimeError("code=232024 no visibility")
            return []

        w._feishu.add_chat_members.side_effect = _add
        # open_id 无映射、API 也查不到 → 标签回退为 open_id 本身
        w._redis.hgetall.return_value = {}
        w._feishu.get_user_by_open_id.return_value = None

        # 吴康乐退群后发来评论（报告人=吴康乐），@ 了不可见的 yangqingyu？
        # 简化：评论人是 yangqingyu，报告人吴康乐退群需要拉回
        w._maybe_handle_confirm_group(
            _issue(), {"body": "信息待确认", "author": {"emailAddress": "yangqingyu@sailyond.com"}},
        )

        # 逐个重试：批量 1 次 + 逐个 2 次
        assert w._feishu.add_chat_members.call_count == 3
        # 可拉回的 ou_wukangle 进 record
        record = json.loads(w._redis.setex.call_args.args[2])
        assert "ou_wukangle" in record["members"]
        assert "ou_yangqingyu" not in record["members"]
        # 群消息提示不可见的 ou_yangqingyu 需人工
        card = str(w._feishu.send_card.call_args.args[1])
        assert "未能自动加入" in card
        assert "ou_yangqingyu" in card

    def test_existing_group_forward_comment_without_new_member(self):
        """已有群且无新成员时，新评论也应转发到群"""
        w = _make_worker()
        w._user_mapper.get_feishu_open_id.side_effect = lambda e: "ou_" + e.split("@")[0]
        # 已有记录包含所有成员
        w._redis.get.return_value = json.dumps({
            "chat_id": "oc_existing",
            "members": ["ou_hejie", "ou_cuihan", "ou_wukangle", "ou_duankaili"],
        })
        # @hejie 反查 Jira 用户 → hejie 已在群里，无新成员
        w._jira.find_user.return_value = [
            {"emailAddress": "hejie@sailyond.com"},
        ]
        w._feishu.get_chat_members.return_value = [
            "ou_hejie", "ou_cuihan", "ou_wukangle", "ou_duankaili",
        ]

        w._maybe_handle_confirm_group(
            _issue(), {
                "body": "信息待确认，@hejie 补充一下",
                "author": {"emailAddress": "wukangle@sailyond.com"},
            },
        )

        w._feishu.create_chat.assert_not_called()
        w._feishu.add_chat_members.assert_not_called()  # 无新成员
        # 评论仍转发到群（卡片）
        w._feishu.send_card.assert_called_once()
        card = str(w._feishu.send_card.call_args.args[1])
        assert "信息待确认" in card
        assert "SMTAOITS-5689" in card


class TestNotifyAssigneeOnCreate:
    """测试创建事件私信经办人（_notify_assignee_on_create）"""

    def _worker(self):
        return _make_worker()

    def test_notifies_when_assignee_differs(self):
        """经办人≠报告人 → 私信经办人"""
        w = self._worker()
        issue = {
            "key": "SMTAOITS-6000",
            "fields": {
                "assignee": {"name": "cuihan"},
                "reporter": {"name": "wukangle"},
            },
        }
        with patch.object(w, "_notify_assignee") as m:
            w._notify_assignee_on_create(issue)
        m.assert_called_once_with("SMTAOITS-6000", "cuihan")

    def test_skips_when_assignee_is_reporter(self):
        """经办人=报告人（默认提交人自己）→ 不重复私信"""
        w = self._worker()
        issue = {
            "key": "SMTAOITS-6001",
            "fields": {
                "assignee": {"name": "wukangle"},
                "reporter": {"name": "wukangle"},
            },
        }
        with patch.object(w, "_notify_assignee") as m:
            w._notify_assignee_on_create(issue)
        m.assert_not_called()

    def test_skips_without_assignee(self):
        """无经办人 → 不私信"""
        w = self._worker()
        issue = {"key": "SMTAOITS-6002", "fields": {}}
        with patch.object(w, "_notify_assignee") as m:
            w._notify_assignee_on_create(issue)
        m.assert_not_called()

    def test_handle_issue_created_only_notifies_assignee(self):
        """即使原群通知开关打开，创建事件也只保留经办人私信。"""
        w = self._worker()
        w._site_config = MagicMock()
        w._is_notification_enabled = MagicMock(return_value=True)
        issue = {
            "key": "SMTAOITS-6003",
            "fields": {
                "assignee": {"name": "cuihan"},
                "reporter": {"name": "wukangle"},
            },
        }
        with patch.object(w, "_send_to_site_chats") as send, \
                patch.object(w, "_notify_assignee") as m:
            w._handle_issue_created(issue)
        # 创建事件不再发群卡片
        send.assert_not_called()
        # 但经办人私信仍发
        m.assert_called_once_with("SMTAOITS-6003", "cuihan")
