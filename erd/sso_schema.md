# SSO Database Schema

> **Note:** This documentation is primarily AI-generated from the source code and may contain inaccuracies. Always verify behavior against the actual implementation.

Source: `roboToald/db/models/sso.py`

## Entity Relationship Diagram

```mermaid
erDiagram
    SSOAccount ||--o{ SSOTag : "has"
    SSOAccount ||--o{ SSOAccountAlias : "has"
    SSOAccount ||--o{ SSOAccountCharacter : "has"
    SSOAccount ||--o{ SSOAuditLog : "has"
    SSOAccount ||--o{ SSOAccountUserShare : "has"
    SSOAccount }o--o{ SSOAccountGroup : "account_group_mapping"
    SSOTag }o--o| SSOTagUIMacro : "references"
    SSOAccount ||--o{ SSOCharacterSession : "has"
    SSOAccountCharacter ||--o{ SSOCharacterSpell : "has"

    SSOAccount {
        int id PK
        int guild_id
        string real_user
        encrypted real_pass
        datetime last_login
        string last_login_by
        int owner_discord_user_id
        text notes
    }

    SSOAccountGroup {
        int id PK
        int guild_id
        string group_name
        int role_id
    }

    account_group_mapping {
        int id PK
        int account_id FK
        int group_id FK
    }

    SSOAccessKey {
        int id PK
        int guild_id
        int discord_user_id
        encrypted access_key
    }

    SSOTag {
        int id PK
        int guild_id
        string tag
        int account_id FK
        int ui_macro_id FK
    }

    SSOTagUIMacro {
        int id PK
        int guild_id
        string tag_name
        blob ui_macro_data
    }

    SSOAccountAlias {
        int id PK
        int guild_id
        string alias
        int account_id FK
    }

    SSOAccountUserShare {
        int id PK
        int account_id FK
        int shared_with_discord_user_id
        datetime created_at
        int created_by_discord_user_id
    }

    SSOShareDisclaimerAcceptance {
        int id PK
        int guild_id
        int discord_user_id
        int disclaimer_version
        datetime accepted_at
    }

    SSOAccountCharacter {
        int id PK
        int guild_id
        string name
        enum klass
        string bind_location
        string park_location
        float level
        bool key_seb
        bool key_vp
        bool key_st
        bool item_void
        bool item_neck
        bool item_lizard
        bool item_thurg
        text notes
        datetime spellbook_updated_at
        int account_id FK
    }

    SSOCharacterSpell {
        int id PK
        int character_id FK
        string spell_name
        int level
    }

    SSOCharacterSession {
        int id PK
        int guild_id
        int account_id FK
        string character_name
        int discord_user_id
        datetime first_seen
        datetime last_seen
    }

    SSORevocation {
        int id PK
        datetime timestamp
        int expiry_days
        bool active
        int discord_user_id
        int guild_id
        string details
    }

    SSOAuditLog {
        int id PK
        datetime timestamp
        string ip_address
        string username
        bool success
        int discord_user_id
        int guild_id
        int account_id FK
        bool rate_limit
        string details
    }
```

## Tables

### SSOAccount

Represents a real EverQuest account with encrypted credentials.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | Discord guild this account belongs to |
| `real_user` | String(255) | NOT NULL | EQ account username (stored lowercase) |
| `real_pass` | EncryptedType(String) | NOT NULL | EQ account password (encrypted at rest) |
| `last_login` | DateTime | default `datetime.min` | Last time this account was used for login |
| `last_login_by` | String(255) | nullable | Display name of the Discord user who last logged in |
| `owner_discord_user_id` | Integer | nullable, indexed | Discord user id of the bot's owner. `NULL` = legacy / admin-only. A non-NULL value grants the owning user full manage rights (`/sso_owner ...`) and login access without needing a matching group role. Admins always retain override. Set via `/sso_admin account reassign` or implicitly when a non-admin uses `/sso_owner account create`. |
| `notes` | Text | nullable | Login notes (plain text, max 500 chars). Sent in `account_tree` and in `login_auth_response.notes`; the proxy shows them on login. |

**Unique constraint:** `(guild_id, real_user)`

**Relationships:** groups (M2M via `account_group_mapping`), tags (1:N), aliases (1:N), characters (1:N, cascade delete), audit_logs (1:N)

### SSOAccountGroup

Links a Discord role to a set of accounts for RBAC.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | |
| `group_name` | String(255) | NOT NULL | Human-readable group name |
| `role_id` | Integer | NOT NULL | Discord role ID granting access |

**Unique constraint:** `(guild_id, group_name)`

**Relationships:** accounts (M2M via `account_group_mapping`)

### account_group_mapping

Junction table for the many-to-many relationship between accounts and groups.

| Column | Type | Constraints |
|---|---|---|
| `id` | Integer | PK |
| `account_id` | Integer | FK -> `sso_account.id` |
| `group_id` | Integer | FK -> `sso_account_group.id` |

**Unique constraint:** `(account_id, group_id)`

### SSOAccessKey

Per-user-per-guild encrypted access key used as the "password" in API authentication.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | |
| `discord_user_id` | Integer | NOT NULL | |
| `access_key` | EncryptedType(String) | UNIQUE, indexed | Generated passphrase (e.g. `ConcentrateRedundantCollar`) |

**Unique constraint:** `(guild_id, discord_user_id)`

Access keys are generated automatically on first request (`/sso access get`) using random verb+adjective+noun combinations from word lists.

### SSOTag

A named tag applied to one or more accounts. Logging in with a tag name picks the least-recently-used inactive account among all accounts sharing that tag.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | |
| `tag` | String(255) | NOT NULL | Tag name (stored lowercase) |
| `account_id` | Integer | FK -> `sso_account.id` | |
| `ui_macro_id` | Integer | FK -> `sso_tag_ui_macro.id`, nullable | Optional UI macro blob |

**Unique constraint:** `(tag, account_id)`

**Tag login selection:** accounts are sorted by a bucketed last-login age (30-second buckets for the first 20 minutes, then all equivalent) with highest character level as tiebreaker.

### SSOTagUIMacro

Stores a UI macro binary blob associated with a tag name. Multiple tags can reference the same macro.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | |
| `tag_name` | String(255) | NOT NULL | Tag name this macro is for (lowercase) |
| `ui_macro_data` | BLOB | NOT NULL | Binary UI macro data |

**Unique constraint:** `(tag_name, guild_id)`

### SSOAccountAlias

An alternative name for a single account. Logging in with an alias resolves to the aliased account directly.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | |
| `alias` | String(255) | NOT NULL | Alias name (stored lowercase) |
| `account_id` | Integer | FK -> `sso_account.id` | |

**Unique constraint:** `(alias, guild_id)`

### SSOAccountUserShare

Direct user-to-user share of an account, independent of Discord role groups. A user who appears in this table for an account gets **login and read access** to that account (not management rights). Owners manage their own shares via `/sso_owner share`; admins can manage any account's shares via `/sso_admin share`.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `account_id` | Integer | FK -> `sso_account.id` (ON DELETE CASCADE), NOT NULL, indexed | |
| `shared_with_discord_user_id` | Integer | NOT NULL, indexed | Recipient of the share |
| `created_at` | DateTime | NOT NULL | When the share was added (UTC) |
| `created_by_discord_user_id` | Integer | nullable | Who added the share (owner or admin) |

**Unique constraint:** `(account_id, shared_with_discord_user_id)` — at most one share row per (account, recipient) pair.

The `SSOAccount.shares` relationship uses `cascade="all, delete-orphan"`, so deleting an account removes its shares automatically (both via ORM cascade and the DB-level `ON DELETE CASCADE`).

### SSOShareDisclaimerAcceptance

Records that a user has acknowledged the account-sharing safety disclaimer before being allowed to add their first direct share via `/sso_owner share add`. Bumping `sso_model.CURRENT_SHARE_DISCLAIMER_VERSION` forces every user to re-accept on their next share.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL, indexed | |
| `discord_user_id` | Integer | NOT NULL, indexed | User who accepted |
| `disclaimer_version` | Integer | NOT NULL | Version of the disclaimer that was shown |
| `accepted_at` | DateTime | NOT NULL | UTC timestamp of acceptance |

**Unique constraint:** `(guild_id, discord_user_id, disclaimer_version)` — at most one row per (guild, user, version).

Checked only on `/sso_owner share add` (admin `/sso_admin share add` is exempt).

### SSOAccountCharacter

Maps a character name and class to an account. Characters have optional bind/park locations and level used for dynamic tag resolution. Zone keys (`key_seb`, `key_vp`, `key_st`) and tracked inventory fields use WebSocket wire names from `WIRE_KEY_TO_ATTR` in `sso.py`. Booleans are tri-state (`null` = unknown). Stack-count columns are nullable integers (`null` = unknown).

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | |
| `name` | String(64) | NOT NULL | Character name |
| `klass` | Enum(CharacterClass) | NOT NULL | Character class |
| `bind_location` | String(64) | nullable | Zone key where character is bound |
| `park_location` | String(64) | nullable | Zone key where character is parked |
| `level` | Float | nullable | Character level (a finite integer or float; not truncated) |
| `key_seb` | Boolean | nullable | Trakanon Idol / Old Sebilis key |
| `key_vp` | Boolean | nullable | Key of Veeshan |
| `key_st` | Boolean | nullable | Sleeper's Key |
| `item_void` | Boolean | nullable | Box of the Void (inventory) |
| `item_neck` | Boolean | nullable | Necklace of Resolution |
| `item_lizard` | Integer | nullable | Lizard Blood Potion stack count |
| `item_thurg` | Boolean | nullable | Vial of Velium Vapors |
| `item_reaper` | Boolean | nullable | Reaper of the Dead |
| `item_brass_idol` | Boolean | nullable | Shiny Brass Idol |
| `item_pearl` | Integer | nullable | Pearl stack count |
| `item_peridot` | Integer | nullable | Peridot stack count |
| `item_mb3` | Integer | nullable | Mana Battery - Class Three stack count |
| `item_mb4` | Integer | nullable | Mana Battery - Class Four stack count |
| `item_mb5` | Integer | nullable | Mana Battery - Class Five stack count |
| `notes` | Text | nullable | Character login notes (plain text, max 500 chars) |
| `spellbook_updated_at` | DateTime | nullable | Server-side only: last accepted `update_spellbook` upload (not exposed on WebSocket/API) |
| `key_seb_updated_at`, `key_vp_updated_at`, `key_st_updated_at`, `item_void_updated_at`, `item_neck_updated_at`, `item_lizard_updated_at`, `item_thurg_updated_at`, `item_reaper_updated_at`, `item_brass_idol_updated_at`, `item_pearl_updated_at`, `item_peridot_updated_at`, `item_mb3_updated_at`, `item_mb4_updated_at`, `item_mb5_updated_at` | DateTime | nullable | Server-side only: last time the matching value column was written (not exposed on WebSocket/API) |
| `account_id` | Integer | FK -> `sso_account.id`, NOT NULL | |

**Unique constraint:** `(name, guild_id)`

**CharacterClass enum:** Bard, Cleric, Druid, Enchanter, Magician, Monk, Necromancer, Paladin, Ranger, Rogue, ShadowKnight, Shaman, Warrior, Wizard

### SSOCharacterSpell

One scribed spell from the character's last accepted `update_spellbook` upload (`/outputfile spellbook`). All rows for a character are replaced on each upload. Server-side only: not in the account tree or any API response.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `character_id` | Integer | FK -> `sso_account_character.id` (ON DELETE CASCADE), NOT NULL | |
| `spell_name` | String(255) | NOT NULL, indexed | Spell name verbatim from the export |
| `level` | Integer | NOT NULL | Level shown in the export |

**Unique constraint:** `(character_id, spell_name)`

### SSOCharacterSession

Tracks contiguous heartbeat sessions for characters. A new row is created when a heartbeat arrives with no recent session (last_seen older than the inactivity threshold). Subsequent heartbeats extend the existing session.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `guild_id` | Integer | NOT NULL | |
| `account_id` | Integer | FK -> `sso_account.id`, NOT NULL | |
| `character_name` | String(64) | NOT NULL | |
| `discord_user_id` | Integer | NOT NULL | Who is playing this session |
| `first_seen` | DateTime | NOT NULL | When session started |
| `last_seen` | DateTime | NOT NULL | Last heartbeat received |

Used to determine `active_character` in the account tree and for session history queries.

### SSORevocation

Blocks a Discord user's access to the SSO system, with an optional time-based expiry.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `timestamp` | DateTime | NOT NULL | When the revocation was created |
| `expiry_days` | Integer | NOT NULL | Days until expiry (`0` = permanent) |
| `active` | Boolean | default `True` | Set to `False` when removed by admin |
| `discord_user_id` | Integer | NOT NULL | Revoked user |
| `guild_id` | Integer | NOT NULL | |
| `details` | String(255) | nullable | Reason for revocation |

A user is considered revoked if any active revocation exists that is either permanent (`expiry_days = 0`) or has not yet expired.

### SSOAuditLog

Records every API authentication attempt for security monitoring.

| Column | Type | Constraints | Description |
|---|---|---|---|
| `id` | Integer | PK, auto-increment | |
| `timestamp` | DateTime | NOT NULL | |
| `ip_address` | String(45) | nullable | Client IP (supports IPv6) |
| `username` | String(255) | NOT NULL | Username used in the attempt |
| `success` | Boolean | default `False` | |
| `discord_user_id` | Integer | nullable | Resolved Discord user (if key was valid) |
| `guild_id` | Integer | nullable | May be NULL for failed attempts |
| `account_id` | Integer | FK -> `sso_account.id`, nullable | Resolved account (if found) |
| `rate_limit` | Boolean | default `True` | Set to `False` when admin clears rate limit |
| `details` | String(255) | nullable | Failure reason or success details |

Rate limiting counts failed attempts for an IP where `success` is false and `rate_limit != False` (`count_failed_attempts`), within `rate_limit_window_minutes` (fallback 30). Threshold is `rate_limit_max_attempts` (config fallback 10). See [`README_API.md`](../README_API.md) and the protocol guide in p99-login-proxy ([`docs/backend-protocol.md`](https://github.com/eq-p99-tools/p99-login-proxy/blob/rust/docs/backend-protocol.md)).

## RBAC Access Model

```
Discord User's Roles    Discord User ID    Discord User ID
        |                      |                  |
        v                      v                  v
  SSOAccountGroup     SSOAccount.owner   SSOAccountUserShare
  (role_id match)     _discord_user_id   .shared_with_discord_user_id
        |                      |                  |
        v                      |                  |
  (account_group_              |                  |
     mapping)                  |                  |
        +----------------------+------------------+
                               v
                     SSOAccount (accessible)
```

A user can access an account if any of the following is true:

1. They hold a Discord role whose ID matches the `role_id` of any group the account belongs to.
2. They are the account's owner (`SSOAccount.owner_discord_user_id` equals the user's Discord id).
3. They have a direct user share (`SSOAccountUserShare`) for the account.
4. They have an `sso_admin_roles` role (admin override via Discord config, not database-backed).

The HTTP/WS login path combines (1)-(3) in a single bulk query (`user_has_access_to_accounts` in `api/server.py`). The WebSocket subscription filter (`ConnectionManager._filter_accessible` in `api/websocket.py`) runs the same check in Python against the eagerly-loaded `groups`, `owner_discord_user_id`, and `shares` fields, so account_tree updates include owned / directly-shared bots even when the user holds no matching role.

Access from a direct user share is read/login only — `SSOAccountUserShare` does **not** grant management rights. Only owners (and admins) can mutate an account.

### Management permissions

`can_manage_account(account, discord_user_id, is_admin)` in `db/models/sso.py` is the single source of truth for "can this user mutate this account?". Used by `/sso_owner` commands to gate updates; admins always pass.

## Dynamic Tags

Dynamic tags are computed zone+class combinations that are not stored in the database. They are generated from hardcoded zone prefixes and class suffixes.

**Zone prefixes:** `vp`, `st`, `tov`, `dn`, `kael`, `pog`, `thurg`, `ss`, `fear`, `vox`, `naggy` (plus aliases `dain`=thurg, `yeli`=ss, `zlandi`=dn)

**Class suffixes:** `bar`/`brd`/`bard`, `clr`/`cle`/`cleric`, `dru`/`druid`, `enc`/`enchanter`, `mag`/`mage`/`magician`, `mnk`/`mon`/`monk`, `nec`/`necro`/`necromancer`, `pal`/`pld`/`paladin`, `ran`/`rng`/`ranger`, `rog`/`rogue`, `sk`/`shadowknight`, `sha`/`shm`/`sham`/`shaman`, `war`/`warrior`, `wiz`/`wizard`

A dynamic tag like `vpclr` resolves to: find inactive characters of class Cleric whose `bind_location` or `park_location` is in the `vp` zone set (`veeshan`, `skyfire`). Among matches, pick the account with the best login-age + level sort key.

## Auth Flow

1. Client sends `POST /auth {username, password}` (or authenticates via WebSocket).
2. API looks up `password` in `SSOAccessKey` to get `discord_user_id` and `guild_id`.
3. API checks for active `SSORevocation` for the user.
4. API resolves `username` through the resolution chain (account -> character -> alias -> tag -> dynamic tag).
5. API checks RBAC: user's Discord roles -> matching groups -> account membership.
6. On success: updates `last_login`, creates a success audit log, returns real credentials.
7. On failure: creates a failure audit log, returns generic 401.
