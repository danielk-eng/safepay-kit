# GAP_COVERAGE — разрывы ЮKassa / MCP и что закрывает SafePay Kit

Источник разрывов: `ARCH_US_VS_YOOKASSA.md`, раздел 5 (G1–G12). Статус на 05.12.2026 после пунктов #1–#14 плана и исправлений по ревью. Контекст — трек 01: агент ведёт платёжный бэк-офис самого бизнеса; таблица показывает, какие слои, которые у Visa/Mastercard/Stripe живут в сети или у PSP, бизнес получает у себя.
Статусы: **covered** — закрыто кодом и тестом; **partial** — закрыто частично, недостающее названо; **missing** — нет.

| # | Разрыв | Статус | Что сделано | Файлы | Тесты | Чего нет |
|---|---|---|---|---|---|---|
| G1 | Нет мандатов агента | **covered** (MVP) | Intent-мандат подписывает владелец (Ed25519, ключ из env), cart-мандат подписывает агент (Ed25519, отдельный ключ) на конкретную корзину: `cart_hash`, сумма, `intent_mandate_id`. Проверка до любого вызова MCP: подпись, срок, отзыв, SKU, лимит на заказ, бюджет, число счетов. Human-not-present.; кошелёк покупателя: мандат подписывает сам покупатель ключом WebCrypto в браузере (`safepay/wallet.py`, `test_wallet.py`) | `safepay/mandates.py`, `safepay/commerce.py` | `test_checkout.py::test_tampered_mandate_rejected`, `test_gaps.py::test_cart_mandate_signed_by_agent_and_chained_to_intent` | Формат SD-JWT/VC как в AP2; intent-мандат владельца подписывается ключом на сервере |
| G2 | Нет бюджета / scoped credential | **covered** | Журнал проводок `reserve → capture / release → refund`, остаток мандата считается из журнала. | `safepay/store.py` (ledger), `Commerce.budget()`, `mandates.budget_from_ledger` | `test_checkout.py::test_budget_reserve_and_release`, `test_gaps.py::test_poll_emits_signed_event_once_and_posts_capture` | Бюджеты поперёк мерчантов |
| G3 | Нет идемпотентности и metadata в MCP | **covered** | Intent store: ключ считает код (`sha256(merchant, checkout, op, mandate, amount, cart_hash, attempt)`), строка до вызова MCP, повтор → тот же счёт, таймаут → `unknown` + блок; владелец разбирает `unknown` (id счёта из ЛК или повтор с новым attempt). Связь заказ↔счёт в таблице intents/orders, маркер заказа в description. | `safepay/intents.py`, `Commerce.resolve_unknown` | `test_gaps.py::test_intent_key_*`, `test_unknown_is_resolved_by_owner_with_invoice_id`, `test_checkout.py::test_timeout_after_create_blocks_blind_retry` | — |
| G4 | Нет машинного чекаута | **covered** (MVP) | ACP-подобная машина состояний над `create_invoice` с CAS-переходами, фид `/api/{m}/feed`, `POST /checkout` с внешним `idempotency_key`, `complete`.; открытый API `/acp/v1/{m}/checkout_sessions` с `Idempotency-Key` (replay/409), `Request-Id`, подписью над `Content-Digest` (`safepay/acp.py`, `test_acp.py`) | `safepay/commerce.py`, `safepay/web.py` | `test_gaps.py::test_illegal_transition_rejected`, `test_web.py::test_feed_and_checkout_api_idempotent` | Fulfillment; совместимость с ACP/Instant Checkout не заявляется |
| G5 | Слабые события, MCP только pull | **covered** | Event gateway: опрос `get_invoice`/`get_payments` и вебхуки (allowlist IP ЮKassa + обязательный re-GET через MCP) → HMAC-подписанные события с дедупом `UNIQUE(object_id,status)`; автомат статусов и журнал слушают только события. Sandbox `payment.succeeded` идёт тем же путём с `source=sandbox`. | `safepay/events.py`, `safepay/web.py` | `test_gaps.py::test_poll_*`, `test_forged_event_fails_verification`, `test_sandbox_*`, `test_webhook_is_reverified_through_mcp`, `test_web.py::test_webhook_rejects_unknown_source_ip` | Вебхук на демо не подключён в ЛК тестового магазина |
| G6 | Нет money-out в MCP, нет least privilege | **covered** | Approval gateway — единственный держатель REST-секрета; агент только `propose_refund/cancel/capture`; исполнение после клика владельца, повторная проверка остатка, `Idempotence-Key`. Опционально отдельный процесс `approval_service.py` (HMAC). Роли customer/owner, аннотации `readOnlyHint`/`destructiveHint`, деструктивные действия только у человека.; собственный MCP-сервер SafePay с этими аннотациями (`safepay/mcp_server.py`, `test_mcp_server.py`); выплаты продавцам тоже только через шлюз (`safepay/payouts.py`) | `safepay/approvals.py`, `safepay/approval_service.py`, `safepay/refunds.py`, `safepay/agent.py` | `test_gaps.py::test_agent_tools_*`, `test_owner_agent_can_only_propose_refund`, `test_gateway_refund_*`, `test_remote_executor_signs_requests`, `test_approval_service_rejects_unsigned` | Реальный REST без ключа не проверен (`mock`) |
| G7 | Нет dunning | **covered** | Умный дожим: тихие часы, привычное время оплат клиента из журнала, последнее напоминание за 2 ч до `expires_at`, стоп по событию, перевыпуск истёкшего счёта в рамках мандата, текст от LLM с суммой и ссылкой из кода. Подписки: recurring-мандат после первой оплаты, списания по расписанию, повторы по причине отказа (soft/hard, день зарплаты), без двойного списания за период. | `safepay/dunning.py`, `safepay/autopilot.py`, `safepay/subscriptions.py` | `test_dunning.py`, `test_autopilot.py`, `test_subscriptions.py` | Автосписания через REST проверены только в `mock` (нет секретного ключа) |
| G8 | Нет ledger и сверки | **covered** (MVP) | Локальный журнал + отчёт сверки: оплаты из `get_payments` без заказа, расхождения статусов, заказы без проводок, `unknown`, суммы, число sandbox-событий. | `safepay/autopilot.py::reconcile`, `safepay/store.py` | `test_gaps.py::test_reconcile_reports_ledger_and_sandbox`, `test_autopilot.py` | `income_amount` (net после комиссии); `get_refunds` в тест-магазине forbidden |
| G9 | Нет доверия к агенту на входе | **covered** (MVP) | Ed25519-подпись запроса (key id, created ±300 с, одноразовый nonce, привязка к методу, пути и X-PAYMENT), allowlist ключей в YAML мерчанта; плательщик = проверенный агент.; риск-скоринг по каналу агента и velocity (`safepay/risk.py`, `test_risk.py`) | `safepay/x402.py`, `merchants/*.yaml`, `examples/x402_agent.py` | `test_gaps.py::test_x402_*`, `test_web.py::test_x402_endpoint_requires_signed_agent` | Полный RFC 9421, ротация ключей |
| G10 | Чек 54-ФЗ не идёт через MCP | **partial** | `build_receipt` из корзины + REST `create_payment` с чеком, hold/capture/cancel; адаптер `mock/live`, эмулятор проверяет чек; агент переключает чекаут на REST, когда клиент дал e-mail для чека. | `safepay/rest.py`, `safepay/rest_mock.py` | `test_rest.py`, `test_rest_flow.py` | Живой прогон: нет секретного ключа магазина |
| G11 | Нет pay-per-call | **covered** | 402-адаптер: `402 + accepts[]` со счётом ЮKassa → повтор с `X-PAYMENT` → 200 + расписка; один счёт на агента и SKU. | `safepay/x402.py` | `test_x402.py`, `test_gaps.py::test_x402_payer_is_the_verified_agent` | Схемы `upto`/`exact`, стейблкоины — не цель |
| G12 | Нет диспутов в API | **covered** (без API ЮKassa) | Dispute desk: кейс вводит владелец (или sandbox-событие), агент собирает пакет — подписанные мандаты (перепроверка подписи), личность агента, мандат покупателя из кошелька, переписка, чек, события, журнал, цепочка аудита; полнота под причину; письмо банку от LLM с фактами из кода; позиция contest/accept; экспорт Markdown/JSON. | `safepay/disputes.py` | `test_disputes.py` | Отправка ответа в банк — вручную через ЛК (API споров у ЮKassa нет) |

Итог: covered 11 (G1–G9, G11, G12), partial 1 (G10: чек через REST проверен только в `mock`).
Раньше: после сессии 03:44 — covered 9, partial 2 (G7, G10), missing 1 (G12); до неё (коммит 400daf6) — covered 1, partial 8, missing 3.

## Бэк-офис: пункты плана #1–#14

| # | Что | Код | Тесты | Ограничение |
|---|---|---|---|---|
| 1 | Собственный MCP-сервер SafePay (Streamable HTTP, роль по токену, `readOnlyHint`/`destructiveHint`, ресурсы feed/policy) | `safepay/mcp_server.py` | `test_mcp_server.py` | — |
| 2 | REST-адаптер `mock/live`, чеки 54-ФЗ, hold/capture | `safepay/rest.py`, `safepay/rest_mock.py` | `test_rest.py`, `test_rest_flow.py` | `live` не проверен: нет секретного ключа |
| 3 | Подписки (прототип протокола): условия и явное согласие плательщика до первого платежа (`/consent` или «согласен» в чате), событие согласия в аудите, правило магазина со ссылкой на `consent_event_id`, перепроверка перед каждым списанием, отмена, повторы по причине отказа | `safepay/subscriptions.py`, `safepay/static/consent.html` | `test_subscriptions.py`, `test_agent.py`, `test_web.py`, eval `security_regressions` | списания идут через REST `mock`; боевой рекуррент требует включения автоплатежей в ЮKassa |
| 4 | Умный дожим | `safepay/dunning.py` | `test_dunning.py` | эффект — в симуляции с указанной моделью клиента |
| 5 | Риск-скоринг заказов и каналов, высокий риск → владелец | `safepay/risk.py` | `test_risk.py` | правила, не обученная модель |
| 6 | Открытый API агентного чекаута `/acp/v1` | `safepay/acp.py`, `docs/AGENTIC_CHECKOUT_API.md` | `test_acp.py` | совместимость с ACP не заявляется |
| 7 | Агент споров | `safepay/disputes.py` | `test_disputes.py` | кейс вводится вручную или sandbox |
| 8 | Аналитический агент на шаблонах | `safepay/analytics.py` | `test_analytics.py` | — |
| 9 | Сплит и выплаты продавцам маркетплейса | `safepay/payouts.py`, `merchants/craft_market.yaml` | `test_payouts.py` | без ключей выплат — ручное исполнение |
| 10 | Кошелёк мандатов покупателя (WebCrypto Ed25519) | `safepay/wallet.py`, `safepay/static/wallet.html` | `test_wallet.py`, `tests/js/webcrypto_wallet_check.mjs` | — |
| 11 | Подключение бизнеса без деплоя | `safepay/onboarding.py` | `test_onboarding.py` | в публичном демо только sandbox-бизнесы |
| 12 | Расширенный eval | `eval/extended.py` | `test_eval_extended.py` | модели поведения клиентов и банков — допущения, указаны в `eval/metrics.json` |
| 14 | Утренняя сводка владельцу | `safepay/briefing.py` | `test_briefing.py` | — |
| 15 | MCP-сервер: prompts и role-scoped resources | `safepay/mcp_server.py` | `test_mcp_server.py` | — |
| 16 | Уведомления владельцу + одобрение в одно касание (HMAC-ссылка на точный эффект) | `safepay/notify.py` | `test_notify.py`, `test_web.py` | мессенджер симулирован |
| 17 | Проактивный агент: брошенные корзины, win-back, здоровье мандата | `safepay/proactive.py` | `test_proactive.py` | только сообщения и предложения, без денег |
| 18 | A/B дожима вживую (умный агент против расписания) | `safepay/ab.py` | `test_ab.py` | — |
| 19 | Торг агентов: политика владельца, подписанное ценовое предложение | `safepay/negotiation.py`, `examples/buyer_agent.py` | `test_negotiation.py`, `test_web.py`, `test_agent.py` | — |

## Исправления по ревью

| Находка | Исправление | Тесты |
|---|---|---|
| Одобрение можно было применить к изменённой корзине | одобрение хранит сумму, валюту и `cart_hash`; правка корзины → `stale`; шлюз перепроверяет и отказывает при несовпадении | `test_checkout.py`, eval `security_regressions.stale_approval_invoices` |
| `curl` x402 в DEMO_SCRIPT давал 401 без объяснения | пример сначала показывает неподписанный 401, затем подписанный 402 | `test_x402.py` |
| Публичный чекаут без подписи и лимита | подпись Ed25519 над `Content-Digest` или bearer, заказ привязан к агенту, лимит в БД; без подписи только в помеченном публичном демо | `test_public_api.py` |
| Нет защиты от изменения контракта MCP | contract guard: `tools/list` + схемы раз в час, `create_invoice` при несовместимости → `contract_blocked` | `test_contract.py` |
| Ручной возврат сразу попадал в журнал | статус `waiting_manual_execution`, проводка только после `get_refunds` или подтверждения владельцем с id возврата | `test_refunds.py` |
| Согласие на подписку выводилось из факта оплаты, а текст согласия генерировался после платежа | точные условия фиксируются до платежа (текст, sha256, время показа), согласие — явное действие плательщика и событие аудита; ключ владельца подписывает только правило магазина со ссылкой на `consent_event_id` | `test_subscriptions.py`, `test_agent.py`, `test_web.py` |
| Сумма возвратов считалась через `max()` | дедуп по id возврата, несопоставимые записи → ручная проверка | `test_refunds.py` |
| Нет оплаты по факту использования (только предоплата) | метры с идемпотентными событиями, лимит периода, закрытие → один счёт через MCP `create_invoice` под мандатом | `test_metering.py`, eval `usage_billing` |
| Риск видел только историю одного бизнеса; агент мог менять имя | реестр агентов по отпечатку ключа Ed25519 поперёк бизнесов, сигнал `agent_unpaid_across`, блок и карантин, velocity по рантайму | `test_kya.py`, eval `kya` |
| Ссылку на оплату нельзя отсканировать с экрана | QR только для сохранённой ссылки ЮKassa своего неоплаченного счёта | `test_qr.py`, eval `qr` |

Не заявляем: совместимость с ChatGPT Instant Checkout, Shared Payment Tokens, сетевыми токенами карт.

Внешние ограничения:
- Счета тестового магазина нельзя оплатить → sandbox-событие через тот же event gateway.
- `create_payment` требует чек 54-ФЗ → REST с секретным ключом или отключение обязательных чеков.
- Секретного ключа REST нет → демо работает в `SAFEPAY_REST_MODE=mock`; без режима возвраты исполняются инструкцией для ЛК (`ManualExecutor`).
- `get_refunds` в тестовом магазине forbidden → ручные возвраты подтверждает владелец с id возврата.
