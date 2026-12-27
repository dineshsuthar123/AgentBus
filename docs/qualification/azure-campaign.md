# Private Azure campaign

Use the [case registry](../../scripts/qualification/live_cases.py) and the exact downloaded main wheel. [Execution and replay](azure.md) require a reviewed isolated host. Preparation reads local records only. It never reads keys, queries a provider, grants approval or dispatches a model.

~~~text
python -m scripts.qualification.azure_campaign --output .tmp/azure-matrix
python -m scripts.qualification.azure_campaign --inputs PRIVATE_EXPORT --output PRIVATE_DRAFT
~~~

The first command emits all 24 cells, unpriced, with contracts.json, JSON schemas, sends and prerequisites. The second consumes the six files below. Use fresh private directories under a mode 0700 parent or restricted NTFS ACL. A complete affordable draft includes campaign.json, costs.md, input copies, and one CASE-SYSTEM-MODE.json budget per cell. File hashes cover exact bytes. Inspect all records before approval. Keep billing and deployment data private.

## Required records

| File | Owner and content |
|---|---|
| request.json | Release owner supplies stable campaign_id, actual main source_sha, wheel_sha256, UTC expires, api_mode, custody_sha256, and requested ceiling_nano_usd. hosts maps Windows and Linux to distinct SHA-256 hashes of each approved host's UTF-8 platform.node(). Use hosted Linux for the latter. Check the delivery receipt and provenance independently. |
| arm.json | Platform owner supplies a sanitized [ARM deployment export](https://learn.microsoft.com/en-us/rest/api/aiservices/accountmanagement/deployments/get?view=rest-aiservices-accountmanagement-2024-10-01) with observed_at, endpoint_sha256, region and value. Each value item retains name, sku.name, properties.model.format/name/version, properties.versionUpgradeOption and properties.provisioningState. Include exactly the distinct configured deployments. |
| deployment_record.json | Independently reviewed Deployments record. Hash the normalized endpoint including /openai/v1/. Match the fresh ARM observation to each of default, planner, coder, reviewer and summarizer. Several roles may share an identical route. Require Succeeded, NoAutoUpgrade, a deployment freeze, and an observation no older than one hour at launch. |
| price_sheet.json | Subscription owner provides a nonempty JSON export covering every deployment, SKU, region, currency, context tier, cache and reasoning class. Verify taxes, rounding and ancillary charges. |
| text_only_contract.json | PriceContract binds both raw digests, valid_until and effective integer nano-USD ceilings per token. Only text-token billing with no additional charges qualifies. Use the highest applicable ceiling across all routes and tiers. |
| framing_proof.json | Independent technical review binds deployment_record_sha256, api_mode, valid_until, input_bound and framing_tokens. For each deployment, supply the exact response_model and a documented basis for that wire field, API limits, byte bound and framing. Record evidence references, precise scope and justification in the four basis fields. |

Use the [Responses contract](https://learn.microsoft.com/en-us/rest/api/aifoundry/azureopenai/responses) or the applicable Chat Completions contract and evidence for the **specific deployed version**. An ARM alias and model version alone cannot establish the returned model string. No automatic concatenation or alias fallback is allowed. Confirm the output parameter, model support and context limits. Verify that every admissible text request, including schemas, repeated instructions and any server-added content, costs at most one input token per serialized body byte plus the stated framing allowance. The shared allowance must fit **every** cell, including the 4,000-token limit. A quota, a sample response, historical usage or pricing cannot establish that bound. The command checks document structure, bindings, identity and arithmetic. Independent reviewers must substantiate the claims. Missing proof blocks execution.

## Spending and custody

Each cell has one attempt. The maximum 184 sends reserve up to 8,269,824 input and 704,512 generated tokens, conditional on proof. For integer rates in nano-USD, the full reserve equals 8,269,824 times the higher input or cached-input rate plus 704,512 times the higher output or reasoning rate. All 24 disjoint amounts must fit the requested ceiling and the single USD 2.56 cap. Unaffordable plans show costs and issue no budgets. Raising the cap or changing the token bound needs explicit policy review.

Use an independently administered, durable, shared append-only claims store supporting atomic exclusive file creation. Its pre-existing custody.json contains a unique store identifier and roots mapping Windows and Linux to their absolute resolved mount paths on the approved hosts. Pin the file digest in request.json. Place the store outside both attempt directories and their restore scope. The custodian must prevent rollback, replacement and deletion, including when a host is restored. A local directory alone cannot guarantee those properties. If unavailable, stop.

After approval the owner supplies the expected campaign.json digest in SYNDRA_AZURE_CAMPAIGN_SHA256 and the selected budget digest in SYNDRA_AZURE_REVIEWED_SHA256 through controlled environment settings. The source custodian separately approves private source inclusion for the same campaign by supplying that campaign digest in SYNDRA_AZURE_PRIVATE_SOURCE_SHA256. Do not self-approve using draft hashes. Set SYNDRA_AZURE_CLAIMS to the retained store and SYNDRA_AZURE_BUDGET to the absolute cell file. Use the existing [execution procedure](azure.md).

The launcher regenerates the full matrix and claims the selected cell before dispatch. Keep the same campaign ID and store on refresh or source changes. The first claim freezes the entire allocation schedule. A new candidate requires reassessment and fresh approval. A previous attempt permanently consumes its slot, even under a new host, new output directory or refreshed export. Never create another campaign to evade an exhausted allocation.

~~~text
python -m scripts.qualification.azure_campaign --report-ledger PRIVATE_DRAFT --output NEW_PRIVATE_REPORT.json
~~~

Read back outcomes with the campaign pin and store. Missing final receipts keep the full cell allocation uncertain. Missing per-send receipts retain the full corresponding reservation. Reported usage costs are upper bounds. Reconcile them with provider billing separately. Keep prior-campaign results outside current acceptance. Inspect each private attempt, invocation and diff before independent adjudication.
