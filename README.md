# 褐界 · 咖啡烘焙拼豆出炉校准

木埠咖啡的六人烘焙和品控组用褐界把拼豆配方、烘焙探针、独立杯测和出杯单串联起来。烘焙师登记时把称量账与滚筒探针 CSV 绑到同一炉次。品控人员拿到盲码后提交杯测，门店只在出杯清单中领取已放行炉次。

过去三类问题拖到班末才发现：同样的拼豆在不同滚筒上套用了同一参考曲线，同一天的重复样本被混进训练与验证，出杯单漏掉了杯测签名。褐界以配方和设备划分历史参考，对日期分组留出，并把独立杯测设置为签发前置条件。

## 一次交班

1. 08:10，操作员从拼豆目录确认 `BROWN-42` 配方为 65% 云南普洱日晒和 35% 危地马拉安提瓜水洗，登记 `BR-1129-01` 和 3600 克生豆。
2. 烘焙师登记 `br-1129-01-drum-a.csv`，标明一爆在第 534 秒、203°C 下豆在第 632 秒。系统封存采集值，计算 15.51% 发展占比。
3. 操作员发起评分。任务进程读取滚筒 A 的 45 个已杯测参考，模型证据返回独立验证日、特征与置信度。
4. 操作员凭密封样袋加发盲杯码。杯测用该码，记录平衡度和感官描述。
5. 管理员核对模型、杯测与校准阈值，为旗舰店午后手冲签发出杯单。
6. 门店读取出杯清单。另一炉 `BR-1129-02` 的探针以 221.5°C 下豆，模型报烘深。品控记录分歧后把该炉留样，清单里只出现已放行炉次。

种子内含上述两炉探针、滚筒 A 的历史参考和第二个未标定的配方 `DOCK-17`。

## 启动

```bash
cp .env.example .env
docker compose up --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://localhost:18422/health
docker compose down
```

网关 API 位于 `http://localhost:18422`，直连 API 位于 `http://localhost:19422`，OpenAPI 位于 `/openapi.json`。PostgreSQL 在本机端口 `17922`。运行 `docker compose ps` 可查看网关、API、评分进程、PostgreSQL 和 Redis。

| 登录账号 | 演示密码 | 主要权限 |
|---|---|---|
| `admin` | `admin-wangxu-demo` | 维护配方和历史参考，接独立杯测，签放行或留样单 |
| `operator` | `operator-wangxu-demo` | 登记炉次、录入探针、请求评分、配发盲码及独立杯测 |
| `viewer` | `viewer-wangxu-demo` | 核验炉次、评分、已签回执和门店清单 |

`POST /auth/login` 接收 `username` 和 `password`，返回后续请求所需的 `Authorization: Bearer <access_token>`。由同一用户登记炉次、录入探针或签发盲码时，该用户不得判定该份盲样。盲杯接口用盲码查验，响应不提供炉次和模型输出。

## 班次盲测选样

每个班次最多盲测四炉，目标是多验模型拿不准的炉次，同时保留一炉对照。

- **开班 `POST /shifts`**（`admin`/`operator`，可选 `seed` 复现随机对照）：候选池为当时**已出评分且从未发过盲码**的炉次。取模型三类预测概率中最高两类之差最小的三炉（差相同按炉次码排序），记为 `uncertain` 槽位 1–3 并按 `gap_min` 入册；再从余下候选中用种子随机抽一炉作为 `control` 槽位 4（`random_control`）。开班即在同一事务内为四炉签发 `CUP-` 盲码。返回体含每袋的炉次码、盲码、前两类概率与差值、抽选方式；`GET /shifts/{ref}` 供开班操作员核对名册。
- **快照与下一班**：开班时把完整候选排名、概率差、随机种子与抽取下标写入班次 `snapshot`/`audit`。开班之后才出分的炉次不进入本班快照，只留给下一班；补位也只从该快照候选中产生。
- **坏袋作废与补位**：`POST /shift-samples/{id}/void`（或 `POST /blind-panel/{盲码}/void`）把未测样袋置为 `void`，同时吊销其旧盲码；此后 `POST /blind-panel/{旧盲码}/result` 一律 409 拒收。`POST /shift-samples/{id}/replace`、`POST /shifts/{ref}/replacements`（可带 `sample_id`/`slot_no`/`blind_code`/`batch_code` 与 `Idempotency-Key`）按原抽法补一袋：不确定槽取快照中尚未占用的下一最小概率差炉，对照槽沿开班随机流继续均匀抽取。
- **并发与重试**：补位在班次行锁内串行化，`shift_samples` 上有“每槽仅一个 active 样袋”和幂等键的部分唯一索引。两人同时对同一袋提交补位只落一袋，后到者返回同一补位；发码失败随事务回滚不留占位，重试（含相同幂等键）不会重复发码或占位。
- **盲码隔离与审计**：杯测人仍只接触 `/blind-panel/{code}`，响应不含炉次与模型信息；品控（`admin`）通过 `GET /shifts/{ref}/audit` 查看候选排名、每炉概率差、种子、随机池/下标和全部抽选与补位流水。`operator` 可读班次名册（含派发所需盲码），审计明细随班次详情返回。

| 请求 | 业务动作 |
|---|---|
| `GET/POST /blends` | 查看拼豆配方或登记新配方 |
| `GET/POST /roasts` | 按滚筒查看炉次或登记一炉 |
| `GET/POST /roasts/{code}/trace` | 保存后查验不可覆写的探针轨迹 |
| `POST /calibration/references`、`GET /calibration/coverage` | 导入独立杯测历史曲线或查验校准覆盖 |
| `POST /roasts/{code}/grade`、`GET /jobs/{id}`、`GET /roasts/{code}/score` | 异步评分并查看校准证据 |
| `POST /roasts/{code}/panel-packet`、`GET /blind-panel/{code}`、`POST /blind-panel/{code}/result` | 用盲码派样、验样和回填感官结果 |
| `POST /shifts`、`GET /shifts`、`GET /shifts/{ref}`、`GET /shifts/{ref}/audit` | 开班选炉：三炉概率差最小的不确定炉 + 一炉随机对照；品控查抽选审计 |
| `POST /shift-samples/{sample_id}/void`、`POST /shift-samples/{sample_id}/replace`、`POST /shifts/{ref}/replacements` | 未测坏袋作废并吊销旧盲码，按开班快照原抽法补位（并发只补一袋、重试不重复占位） |
| `GET/POST /roasts/{code}/disposition`、`GET /service-loadout` | 签看处置单，读门店交接单 |

## 模型与放行口径

探针输入为从零起计的时间秒、豆温、排气温度和一爆时间。特征为下豆秒、下豆温、发展时间百分比、末段豆温升速（°C/min）和发展阶段的平均排气温。随机森林含 72 棵树，种子为 89，预测分类为欠熟、平衡与烘深。训练限同拼方同滚筒且早于当前上海当地烘焙日的参考，每个参与拟合的日期均包含三个杯测级别。至少需要三个完整日期及 18 条参考。三折 GroupKFold 按日期留组，记录每折平衡准确率及输入摘要 SHA-256。放行要求平均平衡准确率至少 0.70、平衡类置信度至少 0.65，且独立杯测判为平衡。无法满足放行条件时，可凭签署的杯测结果留样待查。合成参考用于复现流程，投产需要本地杯测档案和门店复审标准。

## 技术与目录

- Python 3.11、FastAPI 和 Uvicorn 提供 JSON API。PostgreSQL 保存实体和持久任务队列，Redis 支持进程心跳，Nginx 转发 HTTP。
- `backend/domain` 内持有领域入参、炉次、轨迹、参考、模型、盲样、班次选样、签单和种子。 `backend/migrations` 负责表与键约束（`040_shift_selection.sql` 为班次、槽位与盲码吊销）。`backend/core` 提供 JWT、审计、事务、错误和运行状态。`backend/scripts/seed_demo.py` 支持按自然键增补演示数据。
- 杯测枚举 `underdeveloped`、`balanced`、`overdeveloped` 与处置枚举 `release`、`hold` 分别出现在 `domain/contracts.py` 和对应 SQL 检查约束。
- 本地开发可先启动 `db`、`redis`，在 `backend` 的 Python 虚拟环境安装 `requirements.txt`，设置 `PROJECT_ID=wangxu-0003`、`DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 与 `SEED_DEMO`，分别运行 `uvicorn main:app` 和 `python -m core.queue_worker`。数据库和 Redis 可用容器内网络地址或配置为本地实例；Compose 写法见 `docker-compose.yml`。
- 环境变量清单见 `.env.example`。数据库密码和签名密钥在定制部署前改为专用随机值。

MIT 许可，详见 `LICENSE`。
