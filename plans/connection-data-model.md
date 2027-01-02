# One user, two kinds of connection

## Database diagram

All ten application tables after migration `ca37d084e12b`. Start at `users`.
Follow `microsoft_connections` to see how notes get fetched, or
`mcp_connections` to see who can read them.

```mermaid
erDiagram
    users ||--o| microsoft_connections : links
    users ||--o{ mcp_connections : authorizes
    users ||--o{ notebooks : owns
    notebooks ||--o{ sections : contains
    sections ||--o{ pages : contains
    microsoft_connections ||--o| graph_budgets : has
    microsoft_connections ||--o{ sync_jobs : authenticates
    users ||--o{ sync_jobs : owns
    notebooks |o--o{ sync_jobs : "is synced by"
    sync_jobs ||--o{ sync_ocr_checkpoints : records
    pages ||--o{ sync_ocr_checkpoints : "has unfinished OCR"

    users {
        int id PK
        text microsoft_oid UK
        text email UK
    }
    microsoft_connections {
        int id PK
        int user_id FK, UK
        text encrypted_msal_token_cache
        enum status
    }
    mcp_connections {
        int id PK
        int user_id FK
        text token_hash UK
        boolean scope_all_notebooks
        int[] notebook_ids
        timestamptz revoked_at
    }
    notebooks {
        int id PK
        int user_id FK
        text onenote_id
        boolean sync_enabled
    }
    sections {
        int id PK
        int notebook_id FK
        text onenote_id
    }
    pages {
        int id PK
        int section_id FK
        text onenote_id
        text content
        tsvector search_vector
    }
    graph_budgets {
        int microsoft_connection_id PK, FK
        timestamptz[] starts
        timestamptz retry_at
    }
    sync_jobs {
        int id PK
        int user_id FK
        int microsoft_connection_id FK
        int notebook_id FK "empty for discovery"
        enum kind
        enum status
        int[] completed_sections
    }
    sync_ocr_checkpoints {
        int job_id PK, FK
        int page_id PK, FK
        string digest PK
        text result
    }
    oauth_login_flows {
        text state PK
        text encrypted_flow
        text external_auth_id
        timestamptz created_at
    }
```

**How to read it** — `PK` means primary key, `FK` foreign key and `UK`
unique key. A circle means zero is allowed, a bar means one and a fork
means many. The diagram shows all foreign keys and selected other fields.
All eleven foreign keys cascade on deletion.

- A job always belongs to one user and one Microsoft connection. A discovery
  job lists notebooks, so only a content job points to a specific notebook.
- `mcp_connections.notebook_ids` and `sync_jobs.completed_sections` are arrays
  maintained by the app. PostgreSQL does not enforce a foreign key on each ID.
- `oauth_login_flows` stands alone because a login can start before a user
  exists. The app consumes this temporary row when the user returns from Microsoft.
- A notebook's OneNote ID is unique within its user, a section's within its
  notebook and a page's within its section. These are composite unique keys.

## Example with two MCP clients

Suppose you connect OneNote once, then give Codex and Claude different access
to your notes. **Microsoft lets the app fetch notes. An MCP token lets a
client read the notes you've shared with it.** The same saved page can serve
both clients.

This is one PostgreSQL database. Each branch shows what belongs to the row
above it. The numbers are example IDs.

```text
users 41  Naeem
│
├── microsoft_connections 52  Linked Microsoft account (at most one per user)
│   ├── graph_budgets 52       One shared budget, created on first use
│   └── sync_jobs 80           Sync notebook 7, with progress saved for retries
│       └── sync_ocr_checkpoints  Temporary OCR for page 30 of job 80
│
├── mcp_connections 63         Codex token for notebook 7
├── mcp_connections 64         Claude token for notebooks 7 and 8
│
├── notebooks 7                CS 246
│   └── sections 21            Lectures
│       └── pages 30           Pointers
└── notebooks 8                Personal
```

The **52** on the budget is the Microsoft connection's ID. It is both the
primary key of the budget and a reference to `microsoft_connections.id`.
That guarantees at most one budget for the account link, even if several
workers or clients cause Graph requests at once.

| Name in the code | What it identifies | Where it matters |
| --- | --- | --- |
| `user_id = 41` | The app account, `users.id` | Owns the notebooks, client tokens and Microsoft link. |
| `microsoft_connection_id = 52` | The saved Microsoft authorization, `microsoft_connections.id` | The encrypted token cache and connection status live here. Sync jobs and the Graph budget reference this ID. |
| `mcp_connection_id = 63` | One issued token, `mcp_connections.id` | The token hash, notebook selection and revocation time belong to this client. |
| `notebook_id = 7` | A local notebook, `notebooks.id` | A content job references the notebook as well as the user and Microsoft link. A discovery job leaves this field empty. |

Each table assigns its own IDs. Equal numbers in different tables imply
nothing unless the schema links them. Microsoft's external account identifier
is stored separately in `users.microsoft_oid`.

## What happens when you use it

**Codex asks “What did I write about pointers?”** The app looks up the token
by its hash. Token 63 allows notebook 7. If both notebooks have sync enabled,
Codex can search CS 246 and Claude can search both. The search reads saved
pages in PostgreSQL and uses zero Microsoft Graph requests.

**You refresh CS 246.** Job 80 records how far the worker gets. Before
each Graph request the worker locks budget 52, records an allowed start and
commits before sending the request. A live notebook listing uses the same
budget. If Microsoft asks the worker to wait, the listing observes that
cooldown too. A separate budget row keeps this frequent write off the
Microsoft credentials row.

**A sync pauses halfway through an attached PDF.** OneNote page 30 contains
a scanned PDF with 100 sheets. If job 80 pauses after 60, the worker can reuse
those 60 OCR results by matching the job, OneNote page and image digest. Once
it assembles the full text, one transaction saves `pages.content`, marks the
page fresh and removes its checkpoints. If the transaction fails, the
checkpoints survive for the next attempt.

**You revoke Codex.** The app sets `revoked_at` on token 63. Claude keeps
access, sync continues, and no pages need to be copied or deleted.

**You disconnect Microsoft.** The app deletes link 52. PostgreSQL removes
its budget, jobs and their temporary OCR results. The user, stored notebooks,
pages and MCP tokens remain. **An unrevoked token can still search previously
synced notes.** Revoke client access separately if that is your goal.

This example uses app-issued MCP tokens. A web client using WorkOS OAuth
gets its grant from WorkOS and has no local `mcp_connections` row. The app
uses `mcp_connection_id = 0` internally for that case and resolves access to
the user's sync-enabled notebooks.

See the [table definitions](../backend/app/models.py), [MCP token lookup](../backend/app/services/mcp_connection_service.py),
[web OAuth lookup](../backend/app/mcp/identity.py) and [Graph rate limiter](../backend/app/services/graph_rate_limiter.py).
