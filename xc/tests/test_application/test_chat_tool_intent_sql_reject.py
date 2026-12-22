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


@pytest.mark.parametrize(
    "prefix,suffix,expected",
    [
        ("zh", "\n请根据上述模板生成 Word 文件", True),
        ("zh", "\n请按照模板要求制作 Word 文件", True),
        ("zh", "\n生成 Word 文件", True),
        ("zh", "\n根据上述模板导出 Word 文件", True),
        ("en", "\nPlease use the template to generate a Word file", True),
        ("en", "\nGenerate a Word file", True),
        ("en", "\nBased on the template, create a Word file", True),
        ("zh_sparse", "\n生成 Word 文件", True),
        ("en_sparse", "\nPlease use the template to export a Word file", True),
        ("zh_wrap", "\n生成 Word 报告？", False),
        ("en_wrap", "\ngenerate a Word report?", False),
        ("zh", "\n请说明如何生成 Word 文件", False),
        ("en", "\nPlease explain how to generate a Word file", False),
        ("zh", "\n请不要生成 Word 文件", False),
        ("en", "\nPlease do not create a Word file", False),
        ("zh", "\n请根据上述模板解释生成 Word 的步骤", False),
        ("zh", "\n请生成\nWord 文件", True),
        ("en", "\nPlease use the template to explain how to generate a Word file", False),
        ("en", "\nPlease use the template to not generate a Word file", False),
        ("zh", "\n请根据模板解释一下如何生成 Word 文件", False),
        ("zh", "\n请根据模板不要生成 Word 文件", False),
        ("zh", "\n请根据上述模板生成 Word 文件，另外核对客户档案总数", True),
    ],
)
def test_long_word_how_to_independent_creation_line(prefix, suffix, expected):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    prefixes = {
        "zh": "如何根据以下模板（" + "模板内容" * 1100 + "）生成 Word 报告",
        "en": "How to use " + "sample " * 1000 + " to generate a Word report",
        "zh_sparse": "如何根据以下模板（" + " " * 5000 + "）生成 Word 报告",
        "en_sparse": "How to use " + " " * 5000 + " to generate a Word report",
        "zh_wrap": "如何根据以下模板（" + "模板内容" * 1100 + "）",
        "en_wrap": "How to use " + "sample " * 1000 + " to",
    }
    assert requires_host_tool_evidence(prefixes[prefix] + suffix) is expected


@pytest.mark.parametrize(
    "task,expected",
    [
        ("不要生成 Word 报告或\n导出 docx 文件。", False),
        ("不要制作 Word 文件或者\n导出 docx 文件。", False),
        ("不用生成 Word 文件以及\n制作 docx 文件。", False),
        ("如何生成 Word 报告以及\n导出 docx 文件。", False),
        ("如何制作 Word 文件或\n导出 docx 文件。", False),
        ("How to generate a Word report and\nexport a docx file?", False),
        ("How to create a Word report or\nexport a docx file?", False),
        ("不要生成 Word 报告并且 \t\r\n导出 docx 文件。", False),
        ("不要生成 Word 报告、\n导出 docx 文件。", False),
        ("如何生成 Word 文件和\n制作 docx 文件。", False),
        ("如何生成 Word 文件及\n制作 docx 文件。", False),
        ("How to generate a Word report AND \t\r\nexport a docx file?", False),
        ("如何生成 Word 文件并\n导出 docx 文件。", False),
        ("请生成 Word 报告和\n导出 docx 文件。", True),
    ],
)
def test_long_word_coordinated_line_wrap_preserves_scope(task, expected):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert requires_host_tool_evidence(task + "背景材料。" * 1100) is expected


@pytest.mark.parametrize(
    "task",
    [
        "不要生成 Word 报告或\n导出 docx 文件。" + "背景材料。" * 1100 + "查询企业客户档案总数",
        "如何根据以下模板（"
        + "模板内容" * 1100
        + "）生成 Word 报告以及\n导出 docx 文件？请生成 Word 文件",
        "How to generate a Word report and\nexport a docx file?"
        + "背景材料。" * 1100
        + "Please generate a Word file",
    ],
)
def test_long_word_coordinated_wrap_keeps_independent_evidence(task):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert requires_host_tool_evidence(task)


@pytest.mark.parametrize(
    "task,expected",
    [
        ("如何生成 Word 报告\n请根据生成 Word 的步骤解释一下操作原理？", False),
        ("如何生成 Word 报告\n根据导出 docx 的说明讲解文件格式？", False),
        ("How to generate a Word report\nPlease use the generate Word report example to explain the process?", False),
        ("如何生成 Word 报告\n请根据制作 Word 文件的教程介绍操作流程？", False),
        ("How to generate a Word report\nUsing the create a Word document example to describe the process?", False),
        ("如何生成 Word 报告\n请根据生成 Word 的步骤制作 Word 文件", True),
        ("如何生成 Word 报告\n根据导出 docx 的说明生成 Word 文件", True),
        ("How to generate a Word report\nPlease use the generate Word report example to create a Word file", True),
        ("如何生成 Word 报告\n请根据生成 Word 的步骤解释一下并生成 Word 文件", True),
        (
            "How to generate a Word report\nPlease use the generate Word report example "
            "to explain and then export a Word file",
            True,
        ),
        (
            "如何生成 Word 报告\n请根据生成 Word 的步骤解释一下操作原理？"
            + "背景材料。" * 1100
            + "查询企业客户档案总数",
            True,
        ),
        (
            "How to generate a Word report\nPlease use the generate Word report example to explain the process?"
            + "背景材料。" * 1100
            + "Please create a Word file",
            True,
        ),
    ],
)
def test_long_word_reference_action_keeps_main_directive(task, expected):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert requires_host_tool_evidence(task + "背景材料。" * 1100) is expected


@pytest.mark.parametrize(
    "task,expected",
    [
        ("请不要生成 Word 文件。\n如何根据模板\n生成 Word 报告？", False),
        ("请不要生成 Word 文件；\n如何根据模板\n生成 Word 报告？", False),
        ("如何生成 Word 文件？\n如何根据模板\n生成 Word 报告？", False),
        ("How to generate a Word file?\nHow to use a template to\ngenerate a Word report?", False),
        ("How to create a Word file;\nHow to use a template to\nexport a docx file?", False),
        ("请不要生成 Word 文件！\r\n如何根据模板\r\n  生成 Word 报告？", False),
        ("如何生成 Word 报告。\n生成 Word 文件", True),
        ("如何生成 Word 报告；\n导出 docx 文件", True),
        ("请不要生成 Word 文件。\n如何根据模板\n生成 Word 报告？查询企业客户档案总数", True),
        ("请不要生成 Word 文件。\n如何根据模板\n生成 Word 报告？\n请生成 Word 文件", True),
    ],
)
def test_long_word_preceding_clause_isolation(task, expected):
    from app.domain.conversation.services.chat_tool_intent import requires_host_tool_evidence

    assert requires_host_tool_evidence(task + "背景材料。" * 1100) is expected
