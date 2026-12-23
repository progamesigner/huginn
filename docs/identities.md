# Identities

Huginn links external identities (a Telegram user, or a user ID asserted by an HTTP application) to a canonical account with its own memory scope. Registration is invitation-only: an operator chooses the target and approves the memory ownership before a recipient claims an account.

## Prerequisites

Identity linking requires PostgreSQL and a dedicated HMAC secret of at least 32 bytes:

- `HUGINN_DATABASE_URL` points to the migrated Huginn database. The `huginn identities` commands read and write it directly.
- `HUGINN_IDENTITY_LINK_SECRET` is generated independently of database and legacy registration credentials. Store it in the deployment secret manager; never log or commit it.

## Issuing registration invites

```sh
# Verify that this user scope is unused in Muninn before authorizing fresh memory.
huginn identities registration-invite primary operator --new-user example-user --confirm-new-scope
# Continue an unowned, existing memory scope; the recipient chooses their handle.
huginn identities registration-invite http:web operator --existing-scope prior-memory
# Revoke an unused registration or link invite by the printed UUID.
huginn identities revoke <invite-id>
```

Memory options:

- `--new-user` locks both the approved handle and its new memory user scope. The operator must check Muninn before passing `--confirm-new-scope`: absence from Huginn's database does not prove that a vault is unused.
- `--existing-scope` locks the existing scope instead.
- These options are mutually exclusive.
- Neither option may name memory already owned by another Huginn account. That account must issue a link invite.
- Reserved names such as `default`, `shared`, `admin`, `system`, `root`, and `anonymous` cannot be new scopes or handles. An operator may explicitly authorize an unowned existing scope with such a name.
- The reserved names apply to account handles and to the Muninn user scope they create. They do not restrict the Muninn `agent` key or scopes that the config injects, such as a shared library with `inject: {agent: default, user: default}`.
- Live invitations reserve their scope until expiry or revocation.
- Registration expires in 10 minutes by default, with a maximum lifetime of 1 day.

Targets and credentials:

- Targets are configured channel names or API key names. Use `channel:<name>` or `http:<key-name>` when a name is ambiguous.
- An invite cannot be redeemed through a different provider or realm.
- Only the operator CLI issues registration invites. Self-service `/invite` always links the sender's existing account.
- The credentials are printed once, and only their HMAC digest is stored.

## Registering from Telegram

In a Telegram private chat, send `/register <code>` or open `https://t.me/<bot>?start=register_<token>`, then send `/iam <handle>` to finish registration.

| Command | Effect |
| --- | --- |
| `/register <code>` | Starts registration with an invite code. |
| `/iam <handle>` | Finishes registration. On a linked identity, `/iam` reports its existing handle. |
| `/identity` | Reports the link. |
| `/invite <target>` | Issues a 10-minute link code. |
| `/displayname <name>` | Updates the display name independently. |

Identity commands refuse group chats and answer "Manage your identity in a private chat." A group member registers or links in a private chat with the bot. The identity belongs to the Telegram user rather than the chat, so the same person is recognized in groups afterwards. Legacy `link_<token>` deep links remain supported.

## Registering over HTTP

HTTP clients use the same bearer token as for [events](http-api.md) and send `X-Huginn-User` with the application's stable user ID (1 to 256 printable characters). Identity resolves as `(http, API key name, asserted ID)`. The API key holder is trusted to assert this ID; the header is not an individual login credential.

- `POST /v1/identity/claim`: `{"code":"...","handle":"example-user","display_name":"Example Person"}`.
- `POST /v1/identity/link`: `{"code":"..."}` for an existing account's link invite.
- `GET /v1/identity`: show the current link.
- `POST /v1/identity/invite`: `{"target":"primary"}` to link your own account.
- `PATCH /v1/identity`: update `display_name`, `locale`, or `time_zone`, for example `{"display_name":"New Display Name","locale":"zh-TW","time_zone":"Asia/Taipei"}`. Null clears a locale or time-zone preference.

## Redemption rules

- Claim and link requests reject extra fields, so recipients cannot change the invite's target or memory mode.
- Account creation, external identity, memory binding, and invite consumption commit together.
- Repeated successful redemption by the same external identity is safe. Another identity cannot reuse the code.
- Expected registration failures leave an audit record without gaining memory access.
- Handles use `[a-z0-9._-]{1,64}`, excluding `.` and `..`. Migration refuses incompatible existing handles before altering the schema.

## Asserted users over HTTP

- HTTP requests honor `X-Huginn-User`.
- Asserted users get separate conversation namespaces within the application. Use `target.chat` to name a thread.
- Omitting the header retains the existing machine actor and conversation namespace.
- File grants follow the exact HTTP conversation scope. Existing key-only grants remain accessible to machine requests made without an asserted user. To use a legacy attachment in an asserted-user conversation, upload it again as that user.
- The application must enforce its own user authentication and file access policy.

## Memory scope binding

- Accounts retain their approved memory user scope.
- Binding `user: memory_scope` selects it explicitly. Deployed `user: handle` bindings also use that approved scope.
- Other `handle` bindings retain the actual handle.
- The agent axis remains controlled by source configuration.
- Unlinked senders have no personal memory binding.
- Handle renaming and memory migration are not supported.

## Administering accounts directly

Operators can still administer canonical accounts and existing links directly:

```sh
huginn identities user create alice "Alice Example"
huginn identities invite alice telegram primary 10m operator --bot-username huginn_bot
huginn identities list alice
huginn identities unlink telegram primary 123456789
```

Service bindings, such as the values that `binding.<service>.<key>` sources inject into tools, have their own commands. Each change is checked and written to the identity audit log:

```sh
huginn identities binding set alice billing identity 42 --approved-by operator
huginn identities binding set alice billing team blue --shared --approved-by operator
huginn identities binding list --user alice --service billing
huginn identities binding remove alice billing identity --removed-by operator
```

Bindings are exclusive by default, which means no other user may hold the same value. `--shared` lets several users hold a value, but a shared binding cannot use a value that someone else holds exclusively. Service and key names use lowercase letters, digits, `_` and `-`. A value may use only the characters that turn-time binding accepts (letters, digits, `.`, `_`, `:` and `-`). A `muninn user` value must also be a valid memory scope and must not be another user's handle.

## Legacy registration cutover

1. Apply all Huginn migrations and create the required canonical users.
2. Do not import a channel-to-user mapping from the old system.
3. Deploy the new identity resolver. Unlinked senders remain isolated anonymous principals and are not denied access merely because they are unlinked.
4. Issue a fresh invite to each user and have them relink through the vendor-verified account.
5. Verify links with `huginn identities list <handle>`, then retire the legacy registration flow and its shared registration secret.
