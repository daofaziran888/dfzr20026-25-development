# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 监察单结案补登

凭已办结的派发任务为原监察单补登未记账的结案依据，保留原接收者、办结时刻和监察单号：

```sh
# 监察员凭业务回执补登（监察单 1）
curl -X POST http://127.0.0.1:8000/api/supervise/1/backfill \
  -H 'Content-Type: application/json' \
  -d '{"task_id":"TASK-...","token":"...","receipt":{"task_id":"TASK-...","result":"完成","summary":"现场复核"}}'

# 提交监察单确认（可带补登对账回执）
curl -X POST http://127.0.0.1:8000/api/supervise/1/confirm \
  -H 'Content-Type: application/json' -d '{"task_id":"TASK-...","reconcile_token":"SUP-RCPT-..."}'

# 重启后按原任务号查看同一轮结案
curl http://127.0.0.1:8000/api/supervise/1/closure
```

只有派发侧已有成功办结事实的任务才能补登或确认；领取中、已撤回或不存在
的任务会被拒绝。同一派发任务重复恢复只保留一份有效结案。派发数据库暂时
不可读时，补登以“待核”结果持久保存并返回 `receipt`（补登对账回执），
凭该回执提交会返回可接续的待核结果；派发查询恢复后，从原监察单重新提交
同一申请即可核对并确认。确认时只关联既有派发记录，不会再次派发。
