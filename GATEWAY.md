# 电话导览的网关实播交割

## 导览请求

沿用 README 的 JSON、路径编码、拍值和收键规则。`POST /calls` 可在原字段外加 `"mode":"gateway"`。开通响应仍含根报读首执。此后，一条原收键结果中的播报对应一次网关动作，录音和它的续听提示合为一条，到期重报也计一条。动作的实际开始由话务网关记认。

| 请求 | 用法及结果 |
| --- | --- |
| `POST /calls/{id}/keys` | 沿用 `request_id`、`tick`、`digits`。整批验键失败返回 422。已绑定批次按原号原参返回进度或原终局。 |
| `GET /calls/{id}/batches/{request_id}` | 查这一批的待核或终局及已核的实播首执。查询可核回事实，查询本身不会开始播报。 |
| `POST /calls/{id}/close` | 沿用 `request_id`。缺挂机或需核实实播时返回 202，核齐后返回原格式的 `recap_id`。 |
| `GET /calls/{id}/history` | 沿用原查询格式。网关通话的事后记录以实际开始的播报为准，可按原首执或复盘查到录音原访谈及拍窗。 |

批次响应含 `request_id`、`status` 和 `airings`。未结返回 202、`pending` 及已经核回的实播首执。未结期间竞争的新收键返回在办批的编号，原新请求随后可再办理。导览端无法确认挂机或实播时可继续返回 202。整批实播齐备返回 200、`completed`，同时保留原收键响应中的批末通话状态及窗口。允许等待前缀或只推进时钟的批次也要按网关确认时仍在通话才算完成。最后一条实播或空批确认若先于挂机，随后挂机时该批原结果仍可复领。

挂机先于尚欠的播报时，该批返回 200、`hung_up` 和实际开始的连续前缀，余项作废。截断批无法开启后续收键窗。批次和历史中的每条网关实播都能通过 `gateway_action_id` 对上网关的动作原执。开通时的根报读仍有原首执。已绑定号改参、串批以及已能核实挂机后的首次收键返回 409。未知通话、批次或首执返回 404。普通通话、原格式旧件以及旧请求重领继续按 README 办理。

## 网关请求

导览与网关可分别启停，各自用持久库。馆内网关有一种固定的放行口径，领取成功时以 `policy` 公布 `whole_batch` 或 `one_at_a_time`。整批口径下，领妥全批后在断联期间仍可按序开始后续播报。逐条口径下，导览端核实上一条已开始才放行下一条。两种口径下，已经获许可的下一条都能在导览端停机时开始，先挂机则任何在途许可均不得再首次开始。

| 请求 | 用法及结果 |
| --- | --- |
| `POST /gateway/calls/{id}/batches/{request_id}/claim` | 传 `{}`，成功返回 200、`policy` 及本次可领取的 `action_ids`。可重新领取以查看当前资格。还需导览端核实时返回 202。合法无播报批可经此办理网关确认，返回的动作数组为空。 |
| `POST /gateway/calls/{id}/batches/{request_id}/start` | 传 `action_id`，成功返回 200 和该动作实播原执。原执可确认 `action_id`、`event_id`、播报 `kind` 及原 `revision_id`，菜单播报的 `revision_id` 为 null。成功动作重投返回原执。越序、失格、已知动作串批或挂机后首次开始返回 409。 |
| `POST /gateway/calls/{id}/hangup` | 传 `{}`，成功返回 200 和这通电话的挂机原件。网关已识别的通话在导览端停机时也能挂机。同一通话重投返回同一原件。 |
| `GET /gateway/calls/{id}` | 返回 `airings` 和 `hangup`，后者在尚未挂机时为 null。实播和挂机原件的 `event_id` 可确定同一通话内的实际先后。未知通话返回 404。 |

## 用样例走一通电话

用 `samples/ferry.json` 的访谈、录音及菜单发行 `ferry-day`。用 `{"call_id":"listener","edition_id":"ferry-day","tick":10,"mode":"gateway"}` 开通。先送 `{"request_id":"wrong","tick":11,"digits":"128"}`。返回 422，网关没有新实播，导览仍在原根窗口、拍 10。

再送 `{"request_id":"listen","tick":11,"digits":"127"}`，领取许可，让网关开始渡船，丢弃这次开播的响应。停导览端，在网关挂牌记录挂机后重投渡船动作，应领回同一原执。已有潮线许可时尝试迟投该动作，应被拒绝。两端重开后查 `listen` 并关话，批次为 `hung_up`，复盘只有根报读和渡船。渡船出处为 `boat-source` 的 `[2,6)`。

用另一通电话完成 127。两条实播按渡船、潮线排列，批末回到 `root`，窗锚定最后一条实际报读。拍 11 收 `1` 的新电话可用于核对无播报批，确认后仍以开通的根报读为锚，前缀为 `1`，截止拍仍为 14。

## 合成话务夹具

`python3 -B gateway_fixture.py --database device.sqlite3 --port 8081` 启动事实端口。端口也提供接收 SQLite 连接的 `create_fact_schema`、`record_fact` 和 `read_facts`。它按调用者交来的动作记事实，原样存值。各通话的动作号分别去重，同动作同内容返回原事实，改内容返回 409。重新打开同一个库可按原次序读回。

`POST /facts/{call_id}` 收 `action_id`、`kind` 和对象 `value`。`kind` 可用 `start` 或 `hangup`。请求附 `X-Fixture-Drop-Reply: 1` 时，成功写入后断开响应。`GET /facts/{call_id}` 返回按 `event_id` 排列的 `events`。办理许可、开播和挂机用上表的业务入口。

项目运行清单为 `.pointwise-runtime.json`。`start` 启动导览 API，`readiness_path` 用于就绪探测，`setup` 是准备命令列表，`verify` 和 `demo` 是核验和演示命令。清单当前的核验运行原回归和夹具测试，演示走原电话导览业务。两端使用各自的库，监听本机回环地址。
