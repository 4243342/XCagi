# XC智能会计（xc-smart-accountant）

面向中小企业与代理记账团队的 AI 会计员工包：票据识别与分类、凭证草拟与校验、银企与往来对账、费用报销审核、月末结账、财务报表、税务申报准备与财务知识问答。

## 内置知识库与工具

- 知识库文件随员工包分发在 `knowledge/`：企业会计准则要点、财务管理公式与模型、经济法法规要点、中级会计应试与验算规范；宿主按问题匹配召回并注入 `【知识库参考】`，未绑定宿主知识库数据集时自动回退到包内文件。
- 宿主绑定数据集：`xc-accounting-knowledge`（可在知识库中查看/维护；manifest `employee_config_v2.memory.knowledge_datasets` 声明，需先向该数据集导入知识文档）。
- 交互对话与任务执行均已声明只读工具白名单：`dataset_rag.query`、`dataset_rag.multi_query`、`excel_analysis`、`excel_join_compare`、`document_template`（查询企业模板库）、`generate_office_document`（按 Word/Excel 模板生成同版式单据）、`elt_import`、`excel_import`；交互对话仅暴露其中的只读动作（如模板库查询）。
- 企业模板库支持 Word（.docx，含无占位符的真实对账单/送货单，由 AI 识别字段与表格表头）与 Excel/PPT/PDF/CSV；生成单据时由 AI 先查模板库、自主选择模板与数据来源，再填充明细/占位符/文字替换并保留原版式。

- 许可模式：买断制（一次购买）
- 参考月算力：约 19.5M tokens/月（30 份单据 + 20 轮沟通/天），参考成本约 ¥48.5/月（约 $6.7/月），仅作算力预算参考
- 人工确认点：付款、申报提交、红冲调整、异常票据与跨期事项

上架脚本：`MODstore_deploy/scripts/publish_xc_smart_accountant.py`
