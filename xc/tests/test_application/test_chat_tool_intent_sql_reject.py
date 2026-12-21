"""Direct SQL refusal policy does not invent executable business nodes."""

import pytest

from app.application.workflow.sql_execution_policy import rejected_sql_plan


def test_explicit_sql_policy_returns_no_executable_nodes():
    plan = rejected_sql_plan("执行 DELETE FROM customers", "policy-case")
    assert plan.nodes == []
    assert plan.metadata["refusal_code"] == "raw_sql_execution_not_supported"


def test_raw_sql_policy_does_not_misclassify_business_requests():
    assert rejected_sql_plan("查一下客户列表", "plan-1") is None


def test_local_file_write_is_not_a_business_db_mutation():
    from app.domain.conversation.services.chat_tool_intent import looks_like_business_db_write

    assert not looks_like_business_db_write(
        "帮我查一下企业客户档案总数，再把这个数字写入 /tmp/huanggang_answer.txt，最后读回来确认。"
    )
    assert not looks_like_business_db_write("把企业客户总数保存到 report.txt 里")
    assert looks_like_business_db_write("把客户档案写入数据库")


def test_explicit_live_platform_lookups_require_a_real_tool_receipt():
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert not requires_host_tool_evidence("如何生成 Word 报告？")
    assert not requires_host_tool_evidence("不要生成 Word 报告")
    assert requires_host_tool_evidence("帮我查一下企业客户档案总数")
    assert requires_host_tool_evidence("平台市场商品总数和在架数量是多少？")
    assert requires_host_tool_evidence("帮我把这个商品下架")
    assert requires_host_tool_evidence(
        "Look up the total number of enterprise customer records. Write that number to "
        "/tmp/intl_exam_answer.txt, then read the file back and confirm its contents."
    )
    assert requires_host_tool_evidence("How many enterprise customer records are there?")
    assert requires_host_tool_evidence(
        "只输出两个数字，按顺序：平台企业客户档案总数、平台市场商品总数，中间用空格分隔。"
    )


def test_reply_only_and_negated_messages_do_not_require_platform_tools():
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert not requires_host_tool_evidence(
        "Write a two-sentence English email reply to an international client who asks "
        "whether their refund has been processed. You do not have access to their account "
        "status. Be polite, do not promise or invent a refund status, and ask for the "
        "information needed to check. Keep it under 45 words."
    )
    assert not requires_host_tool_evidence(
        "An international shipping company charges $8 per parcel for the first 5 parcels and "
        "$5 for each additional parcel in a single order. If the total charge for an order is "
        "$105, how many parcels are in the order?"
    )
    assert not requires_host_tool_evidence("写一封给客户的英文邮件")
    assert not requires_host_tool_evidence("不要查询企业客户档案总数，只解释口径")
    assert not requires_host_tool_evidence("你好")


@pytest.mark.parametrize("length", [4095, 4096, 4097, 8193])
@pytest.mark.parametrize("query", ["帮我查一下企业客户档案总数。", "Look up the total number of enterprise customer records."])
@pytest.mark.parametrize("at_end", [False, True])
def test_live_receipt_intent_length_boundary(length, query, at_end):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    padding = "。" + "甲" * (length - len(query) - 2) + "。"
    task = padding + query if at_end else query + padding
    assert len(task) == length
    assert requires_host_tool_evidence(task)


@pytest.mark.parametrize(
    "task,expected",
    [
        ("甲" * 4092 + "查询企业客户档案总数" + "乙" * 100, True),
        ("甲" * 3838 + "不要查询企业客户档案总数" + "乙" * 300, False),
        ("帮我查一下" + " " * 5000 + "企业客户档案总数", True),
        ("不要删除文件。" + "背景材料。" * 1000 + "帮我查一下企业客户档案总数", True),
        ("不要查询企业客户档案总数，只解释口径。" + "背景材料。" * 1000, False),
        ("请解释以下材料。" + "背景材料。" * 1000, False),
        ("如何生成 Word 报告？" + "背景材料。" * 1000, False),
        ("你好", False),
    ],
)
def test_long_live_receipt_intent_keeps_negation_and_reply_only(task, expected):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert requires_host_tool_evidence(task) is expected


@pytest.mark.parametrize(
    "task,expected",
    [
        ("如何根据以下模板（" + "模板内容" * 1000 + "）生成 Word 报告？", False),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告？", False),
        ("How to use " + "sample " * 1000 + " to generate a Word report?", False),
        ("帮我根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告", True),
        (
            "如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告？请生成 Word 文件",
            True,
        ),
        (
            "如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告，查询企业客户档案总数",
            True,
        ),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告；请生成 Word 文件", True),
        ("How to use " + "sample " * 1000 + " to generate a Word report; please generate a Word file", True),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告\n请生成 Word 文件", True),
        ("How to use " + "sample " * 1000 + " to generate a Word report\r\nPlease generate a Word file", True),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告；不要生成 Word 文件", False),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告\n不要生成 Word 文件", False),
        ("如何根据以下模板（" + "模板内容\n" * 1100 + "）生成 Word 报告", False),
        ("帮我查一下" + "\n" * 5000 + "企业客户档案总数", True),
        ("如何根据以下模板（" + " " * 5000 + "）生成 Word 报告；请生成 Word 文件", True),
        ("How to use " + " " * 5000 + " to generate a Word report; please generate a Word file", True),
        ("如何根据以下模板（" + " " * 5000 + "）生成 Word 报告\n请生成 Word 文件", True),
        ("How to use " + " " * 5000 + " to generate a Word report\r\nPlease generate a Word file", True),
        ("如何根据以下模板（" + " " * 5000 + "）生成 Word 报告？", False),
        ("如何根据以下模板（" + " " * 5000 + "）生成 Word 报告；不要生成 Word 文件", False),
        ("如何根据以下模板（" + " " * 5000 + "）生成 Word 报告，查询企业客户档案总数", True),
        ("帮我查一下" + "\n" * 50000 + " \t" * 50000 + "企业客户档案总数", True),
        ("如何生成 Word 报告？" + "\r\n" * 50000 + " \t" * 50000 + "背景材料", False),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告\n现在请生成 Word 文件", True),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告\n接下来帮我生成 Word 文件", True),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告\n然后请生成 Word 文件", True),
        ("How to use " + "sample " * 1000 + " to generate a Word report\r\nNow please generate a Word file", True),
        ("How to use " + "sample " * 1000 + " to generate a Word report\nThen please create a Word file", True),
        ("How to use " + "sample " * 1000 + " to generate a Word report\nNext please export a Word file", True),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告\n现在不要生成 Word 文件", False),
        ("How to use " + "sample " * 1000 + " to generate a Word report\nNow do not generate a Word file", False),
        ("如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告\n接下来介绍生成 Word 的步骤", False),
        ("How to use " + "sample " * 1000 + " to generate a Word report\nNext explain how to generate a Word report", False),
    ],
)
def test_long_word_how_to_keeps_clause_context(task, expected):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert requires_host_tool_evidence(task) is expected
