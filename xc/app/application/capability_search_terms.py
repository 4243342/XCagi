"""Search vocabulary for capability discovery; never a grant or registered action."""

DOMAIN_CONCEPTS = (
    ("库存", "存货", "仓里", "仓储", "仓库", "余量", "现货", "缺货", "入库", "出库", "调拨", "inventory", "stock", "warehouse"),
    ("商品", "产品", "货品", "物料", "sku", "product", "goods", "material"),
    ("采购", "进货", "采买", "补货", "purchase", "procurement", "replenishment"),
    ("销售", "卖出", "销货", "订单", "下单", "开单", "报价", "sales", "sell"),
    ("交付", "履约", "客户上线", "客户实施", "delivery", "fulfillment", "onboarding"),
    ("出货", "发货", "寄出", "运单", "物流", "shipment", "shipping", "logistics"),
    ("客户", "客商", "买家", "customer", "client"),
    ("供应商", "供货商", "vendor", "supplier"),
    ("财务", "账务", "会计", "记账", "收入", "支出", "营收", "费用", "交易", "流水", "凭证", "账本", "finance", "financial", "accounting", "ledger", "transaction", "income", "expense", "revenue"),
    ("考勤", "出勤", "缺勤", "迟到", "打卡", "attendance", "timekeeping"),
    ("薪资", "工资", "薪酬", "payroll", "salary", "wage"),
    ("排班", "班次", "轮班", "shift", "roster", "schedule"),
    ("对账", "账单", "账务核对", "reconciliation", "statement"),
    ("发票", "开票", "票据", "invoice", "billing"),
    ("售后", "维修工单", "客诉", "after-sales", "support_ticket"),
    ("市场", "商店", "商城", "上架", "market", "marketplace", "store"),
    ("员工", "同事", "人员", "岗位", "employee", "staff", "personnel"),
    ("文档", "文件", "报告", "document", "report", "file"),
    ("表格", "工作簿", "电子表格", "excel", "spreadsheet", "workbook"),
    ("预订", "预约", "订房", "booking", "reservation"),
)
ACTION_CONCEPTS = (
    ("查询", "查看", "查找", "读取", "看看", "检索", "read", "query", "get", "list", "search"),
    ("统计", "总览", "汇总", "合计", "多少", "几个", "几件", "overview", "count", "total", "aggregate"),
    ("新建", "新增", "创建", "录入", "登记", "建", "记录", "写入", "入库", "出库", "下单", "下订单", "开单", "生成", "打印", "create", "add", "register"),
    ("修改", "更新", "调整", "更正", "update", "edit", "correct"),
    ("导出", "下载", "export", "download"),
    ("导入", "上传", "import", "upload"),
    ("核验", "核对", "校验", "复核", "verify", "validate", "check"),
)
