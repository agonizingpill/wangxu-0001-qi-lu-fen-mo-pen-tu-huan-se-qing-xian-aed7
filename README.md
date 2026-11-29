# 漆路 · 粉末喷涂换色清线

Vela 五金涂装组有两间喷房、六名操作员和一名班长。换色前，操作员记录旧粉隔离和清线试片，后台用实验室标样估计夹色风险。班长依据当前试片和独立首件读数确认新色，下一班从交接记录读取已放行的颜色。

车间目前用纸单记录上一色、用纸箱标签追溯回收粉，再由班长逐张对照试片。跨班最常见的问题是上一色过期、复洗后误拿旧试片及已清线但未验首件。工单系统提供目标颜色，漆路接管换色见证与放行，正式工单从交接接口读取签条和实测值。

## 本地启动

```sh
cp .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://127.0.0.1:18420/health
```

HTTP 网关监听 `127.0.0.1:18420`，FastAPI 直接监听 `127.0.0.1:19420`，PostgreSQL 监听 `127.0.0.1:17920`。两种 HTTP 访问方式共享 `/openapi.json`。Nginx 转发请求，FastAPI 管理业务事务，worker 从 PostgreSQL 领取作业，Redis 持有 worker 的实时心跳。

```sh
curl -fsS http://127.0.0.1:18420/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"operator","password":"operator-wangxu-demo"}'
```

后续业务请求携带登录返回的 `access_token`，格式为 `Authorization: Bearer <access_token>`。

| 演示账号 | 密码 | 权限 |
|---|---|---|
| `admin` | `admin-wangxu-demo` | 喷房和标样登记、排换色单、清线见证、独立签首件、读审计 |
| `operator` | `operator-wangxu-demo` | 排换色单、签回收粉隔离、录试片和查询作业 |
| `viewer` | `viewer-wangxu-demo` | 查询喷房、换色进度、隔离记录和首件交接 |

`SEED_DEMO` 控制启动时装载的本地演示数据。种子包括南侧 `LINE-V7`、北侧 `LINE-V8`、144 条可重放的模拟标样及三个账号。手动种子命令可重复运行。单独执行 Python 时，从 `backend/` 安装 `requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`PROJECT_ID` 和 `JWT_SECRET`，分别运行 `uvicorn main:app` 和 `python -m core.queue_worker`，用上面的 seed 命令完成数据库初始化。

## 车间交接

1. 08:30，操作员登记工单 `SHOP-0826`，在 `LINE-V7` 把石墨黑 `graphite` 换成象牙白 `ivory`。同一喷房只保留一张未放行的换色单。
2. 08:38，将 900 克旧粉入隔离桶 `QB-0826-1` 并封签。完成 40 秒清线后采集 `CT-0826-1`。
3. 08:42，试片录得 12 个异色点、色差 4.5 及残粉 100 毫克。worker 回写模型判定 `hold`，喷房仍保留石墨黑交接状态。
4. 08:50，创建新的隔离记录并清线 210 秒。复测 `CT-0826-2` 的残粉为 3 毫克、色差 0.08、异色点为零。模型判定 `inspect`，允许班长进入首件独立核验。
5. 09:00，班长在首件 `FA-0826-2` 上实测色差 1.4，记录该次阻断。值班人员再次清线并采集第三轮试片。
6. 09:12，班长核验独立的首件 `FA-0826-3`，实测色差 0.25、1 个异色点。签放行后才把喷房当前色改为象牙白。
7. 09:18，下一班读 `/changeovers/CO-0826/handoff`，根据已签记录建立象牙白到墨绿的下一张工单。

| 职责 | API | 业务约束 |
|---|---|---|
| 喷房与换色序列 | `GET/POST /lines`、`GET/POST /changeovers`、`GET /changeovers/{code}` | 出发颜色等于当前已放行颜色，单线单活动工单 |
| 隔离及试片 | `POST /changeovers/{code}/isolation`、`POST /changeovers/{code}/coupons`、`GET /changeovers/{code}/cleanout` | 每轮引用唯一已封隔离桶，只登记一张试片，留存各轮证据 |
| 标样与模型 | `GET /calibration/coverage`、`POST /calibration/references`、`GET /jobs/{job_id}` | 标样以唯一编号追加；词汇覆盖、样本量和标签双类是计算条件 |
| 首件与交接 | `POST /changeovers/{code}/first-article`、`GET /changeovers/{code}/handoff` | 首件须独立于试片人员、与当前轮和目标颜色一致；色差 ≤1.0 且异色点 ≤2 |

## 成品退回后的留样追查

成品因夹色退回后，班长对**同一喷房**立案追查：从涉事首件（其换色单与放行试片）起，收集该喷房此后所有**已放行首件的留样**。追查范围止于“此后最早放行且复检正常”的留样之前——即界点留样及其后留样都在界外；还没收到任何正常回单时不设界点，期间新放行的留样经 `POST /traces/{code}/include` 刷新后也纳入追查。

立案时把当前标样语料整体冻结为快照（含条数与 SHA-256）。每条留样对应试片都用**这份开案标样**重估夹色风险，复验队列按“算不出的排最前、随后风险高的先验、最后按放行顺序”排序，结果与所用语料指纹随留样留存。晚到的复检回单到达后，按放行顺序重新划界：界点可前移，新出界的留样立即停止发出；已经领走的留样不受影响，照常收复检结果。

| 职责 | API | 业务约束 |
|---|---|---|
| 立案追查 | `POST /traces` | 同一喷房同时只允许一个未结案追查；冻结开案标样，从涉事首件起收集同喷房放行留样 |
| 追查详情与复验队列 | `GET /traces/{code}` | 返回界点、界内/界外留样、风险重估与 `worklist_order`（算不出的排最前） |
| 纳入新放行留样 | `POST /traces/{code}/include` | 无正常回单时把立案后新放行的留样按同一标样快照重估并纳入 |
| 登记复检回单 | `POST /traces/{code}/items/{changeover_code}/reinspection` | 正常回单按放行顺序重新划界；每条留样只登记一次，界外但已领走的仍可登记 |
| 发样与回执 | `POST /traces/{code}/items/{changeover_code}/dispatch` | 界外留样停止发出；回执丢失重试幂等不重复发样，回执编号全表唯一 |
| 结案 | `POST /traces/{code}/close` | 结案后拒绝再发样、复检或纳入；全程写 `investigation_events` 留痕 |

## 模型口径

每项作业读取按标样编号排序的历史，分别独热编码上色和目标色，标准化清线时长、试片异色点、色差、残粉质量，使用 L2 正则化逻辑回归计算夹色概率。概率达到 0.45 时进入复洗，其他结果进入人工首件核验。作业保留概率、阈值、样本数和训练语料 SHA-256。训练至少需要 24 个标样、两个标签类别及对应的新旧颜色词汇。模拟标样使用随机种子 31109，模型参数固定，回放同一输入得到同一结论。

## 结构及配置

| 路径 | 职责 |
|---|---|
| `backend/domain/` | 换色约束、隔离计量、校准样本、模型、独立首件、留样追查、HTTP 路由 |
| `backend/migrations/` | PostgreSQL 领域表、唯一索引、外键 |
| `backend/core/` | JWT、异常映射、请求 ID、审计、队列、心跳 |
| `backend/tests/` | 追查纯规则与事务编排的离线单元测试（`python -m pytest tests/`） |
| `backend/scripts/seed_demo.py` | 演示数据初始化、内容指纹 |
| `gateway/default.conf` | API 转发 |
| `docker-compose.yml` | 网关、API、worker、数据库、Redis |

`Color` 和 `Phase` 在 `domain/grade_policy.py` 定义，并在 PostgreSQL 迁移中用 CHECK 约束落地。角色权限由 `core/access.py` 以及各路由声明。端口、数据库密码、JWT 密钥、自动种子和各演示密码均可由 Compose 环境变量覆盖。运行技术包括 Python 3.11、FastAPI、scikit-learn、PostgreSQL、Redis 与 Nginx。

代码按 [MIT](LICENSE) 许可。清理本地容器可执行 `docker compose down`。
