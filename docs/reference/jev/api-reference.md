# Jev HTTP API, Models & Limits Reference

> Verified against `https://api.typesafe.ai/openapi.json` (v0.2.0) and `docs.typesafe.ai/{models,api/errors,images,changelog}`.

## Endpoints & Authentication

- **Base URL:** `https://api.typesafe.ai`
- **Auth header:** `Authorization: Bearer <TYPESAFE_API_KEY>` (strip leading/trailing whitespace & UTF-8 BOM from key files).
- **`GET /v1/models`** returns a `models` array. Each entry has a `name`, `description`, and `release_date`.
- **`POST /v1/systemone`** → Evaluates one `state` against a map of named `questions` in parallel.

## Required & Optional Headers

| Header | Value | Purpose |
| - | - | - |
| `Authorization` | `Bearer <key>` | Required on every request. |
| `Content-Type` | `application/json` or `multipart/form-data` | Prefer `multipart/form-data` whenever sending images. |
| `TypeSafe-Danger-Zone-Images` | `true` | **Required** for any request containing `assets` (images) or any `box` question. Dreamer-ready preview feature. |
| `TypeSafe-Danger-Zone-Long-Context` | `true` | Raises both `per_request_context` and `per_question_context` from `64k/32k` to **`262k` tokens** (same per-token price; latency grows and accuracy may degrade on very long states). |
| `Content-Encoding` | `gzip`, `x-gzip`, or `zstd` | Optional single-layer request body compression (`zstd` window `<= 8 MiB`). `32 MiB` limit applies to both compressed and decompressed sizes. |

## Models, Aliases, Pricing & Context Limits

| Model ID | Release Date | Support | Input Price | Output Price | Default Context (Per-Request / Per-Question) | Long-Context Header | Modalities | Primitives |
| - | - | - | - | - | - | - | - | - |
| `jev-1.16.0` | 2026-12-16 | **LTSafe** (24 mo, through 2028-12-16) | **`$0.021 / 1M`** promo through 2026-12-31 UTC (`$0.042 / 1M` std) | **Free** | `64k` / `32k` tokens | `262k` / `262k` | Text + Images (improved) | `choice`, `score`, `noul`, **`box`** |
| `jev-1.14.0` | 2026-10-14 | Standard | `$0.042 / 1M` (`$42 / 1B`) | **Free** | `64k` / `32k` tokens | `262k` / `262k` | Text + Images | `choice`, `score`, `noul`, **`box`** |
| `jev-1.13.0` | Earlier | Standard | `$0.042 / 1M` (`$42 / 1B`) | **Free** | `64k` / `32k` tokens | `262k` / `262k` | Text + Images | `choice`, `score`, `noul` (no `box`) |

- **LTSafe guarantee:** `jev-1.16.0` is TypeSafe's first Long-Term Support model (24-month guaranteed lifespan through at least December 16, 2028, plus at least 12 months' retirement notice).
- **Regional endpoint:** Default `api.typesafe.ai` routes dynamically; `api.us.typesafe.ai` pins US-only processing at **1.1×** the model rate.
- **Pinning rule:** Pin `jev-1.16.0` whenever thresholds or evals are calibrated; always log `response["model"]` (returns the concrete versioned ID) and re-verify thresholds when migrating across major releases.
- **Context definitions:**
  - `per_request_context`: `state` + **all** questions combined.
  - `per_question_context`: `state` + **any single** question.
  - No hard cap on question count; only context limits apply.
- **Image billing:** Images count as regular input tokens in `usage.input_tokens` at the same model rate (`$0.021/Mtok` promo for `jev-1.16.0` through 2026-12-31 UTC; `$0.042/Mtok` standard — no separate image surcharge).
- **Data policy:** TypeSafe does **not** train on customer requests or responses (zero-data-retention available for enterprise).

## Request Envelope (`POST /v1/systemone`)

```json
{
  "model": "jev-1.16.0",
  "state": { "photo": "img-board" },
  "assets": {
    "img-board": {
      "type": "image",
      "part": "board"
    }
  },
  "questions": {
    "circle": { "type": "noul", "instructions": "Does the photo contain a circle?" }
  }
}
```

Send this JSON in the multipart `request` part with a PNG or JPEG in the `board` part. The response below illustrates the shape of a reply. Its scores and usage are examples.

### Multipart vs Base64 Upload Rules

- **Prefer `multipart/form-data`** for images: raw binary bytes avoid base64's ~33% inflation (which counts against the `32 MiB` body limit).
  1. First part **must** be named `request` with `Content-Type: application/json`.
  2. Each image gets its own part with a unique, non-empty name (cannot be `request`) and `Content-Type` in `image/png`, `image/jpeg`, `image/jpg`, `application/octet-stream`, or omitted.
  3. Exact 1-to-1 binding: every file part must be referenced by `assets[ref].part` for exactly one asset (unused parts, duplicate part refs, or missing parts all return `400`).
  4. If both `part` and `data_base64` are supplied on an asset, `part` wins.
- **Base64 JSON fallback:** requires lowercase `format` (`"png"`, `"jpg"`, or `"jpeg"`), standard base64 with `=` padding, no whitespace/newlines, no `data:...;base64,` URI prefix. The server detects actual format from magic bytes.

## Response Envelope

```json
{
  "model": "jev-1.16.0",
  "answers": {
    "circle": { "type": "noul", "noul": 0.84 }
  },
  "usage": {
    "input_tokens": 1430,
    "output_tokens": 84
  }
}
```

## Hard Request Rules & HTTP Error Codes

| Rule | Limit / Requirement | Violation Status |
| - | - | - |
| Body size | `<= 32 MiB` (headers excluded; applies to both compressed & decompressed payload) | `413` |
| Encoding | UTF-8 JSON without BOM | `400` |
| Nesting depth | `<= 64` nested levels in `state`, `instructions`, or `criteria` | `400` |
| Numbers | Finite numbers only (no `NaN`, `Infinity`, `1e400`; stringify big IDs) | `400` |
| Compression | Single layer of `gzip` / `x-gzip` / `zstd` (`window <= 8 MiB`) | `415` (unsupported) / `400` (malformed) |

| Status | Meaning & Required Handling |
| - | - |
| `400 Bad Request` | Broken request rule, missing `TypeSafe-Danger-Zone-Images: true`, invalid/too-small/unreferenced image, broken multipart binding, or `max_tokens_exceeded`. Fix payload; do not retry blindly. |
| `401 Unauthorized` | Missing or invalid API key. |
| `413 Payload Too Large` | Over `32 MiB` body/images/expanded-request limit, image file `> 16 MiB`, side `> 1568 px`, area `> 2,458,624 px`, or reference-key byte limit exceeded. |
| `415 Unsupported Media Type` | Unsupported `Content-Encoding` or multiple compression layers. |
| `422 Unprocessable Entity` | Schema validation failure (`detail` lists `loc`, `msg`, `type`). |
| `429 Too Many Requests` | Organization RPS or TPS rate limit exceeded. **Retry with exponential backoff and honor `Retry-After`.** |
| `529 Overloaded` | Temporary backend overload. **Retry with exponential backoff.** |

**Failure discipline:** Never silently coerce an API error into `"no"` or a default answer; propagate or handle explicitly.
