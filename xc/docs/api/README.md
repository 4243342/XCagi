# API 快照与前端接口指南

本目录包含面向前端和集成测试的 API 快照与说明。

- `openapi.json`：由 CI 在每次构建时从运行中的 FastAPI 应用导出，用于前端对照与契约检查。

如何在本地生成快照（开发者）：

```bash
# 在后端可启动的环境下运行（能 import app.fastapi_app）
python -c "from app.fastapi_app import get_fastapi_app; import json; json.dump(get_fastapi_app().openapi(), open('docs/api/openapi.json','w'), ensure_ascii=False, indent=2)"
```

前端开发者使用方式：
- 用作 mock server contract，或与 `frontend/src/utils/apiBase.ts` 对照接口名称与路径。
- 若 CI 报告 openapi.json 有改动，请同时更新前端的调用代码或与后端协商接口变更。


## 历史任务只读对账

使用原账号和原租户请求 `GET /api/agent/tasks/{task_id}/snapshot`。核对 `data.snapshot_only` 为 `true` 后再记录结果。返回 404 或缺少该标志时停止本条取证，避免自动改用普通详情接口。普通详情读取可能将已拒绝的审批决定补写到任务和队列。

- 记录部署 SHA、采集时间、任务 ID、当前运行 ID 和尝试次数。对照 `active_run`、`runs` 和 `execution`，核对租约心跳、领取次数及最后错误。定时任务可将 `history_next` 作为下一页的 `history_before`。
- `history_executions` 与当页 `runs` 顺序一致。逐项按 `run_id` 核对原尝试编号 `attempt`、持久化的运行状态 `run_status` 和该次队列摘要 `execution`。同一尝试可被领取多次。缺少原件、尝试编号无效或身份不一致时，队列摘要为 `null`，不能据此判为未执行。未识别的错误码以 `unclassified_failure` 表示。旧版接口没有此数组时，历史队列仍待核实。
- 快照保留原有的公开状态投影，可能与尚未同步的审批决定不同。它不提供操作按钮权限，读取也不会标记已读。领取次数只表示队列领取情况。业务结果须与原始工具回执、目标系统记录和产物逐项核对。
- 缺少关联原件或记录相互矛盾时保留未知状态，不依据进度百分比重放任务。快照可能包含业务数据，请在原授权范围内保存。
