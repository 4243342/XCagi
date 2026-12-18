"""Direct SQL refusal policy does not invent executable business nodes."""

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
