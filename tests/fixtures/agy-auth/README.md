# agy-auth fixtures

Made-up credentials (no real tokens), written by agy-auth's own Go code so the tests can
check that zorua reads agy-auth stores byte for byte the way agy-auth writes them.

- `plain/<id>.json`: the three credentials as agy would write them (alice: personal Google
  sign-in with an unknown extra field; bob: no id_token, expired access token, has a refresh
  token, alias `work`; carol: Google Cloud sign-in, project `My-Proj`).
- `store/`: an agy-auth store holding them, made by `NewStore(dir).Upsert(...)` from
  agy-auth's `internal/cli` package (github.com/fikrilal/agy-auth) in a scratch copy of its
  source: `registry.json`, `encryption.key` (a throwaway test key), encrypted
  `accounts/<id>.json` snapshots (`agy-auth-encrypted:v1:`, AES-256-GCM) and one
  `accounts/<id>.installation_id`.

The account ids, fingerprints and emails in `store/registry.json` are agy-auth's own
results, so `tests/test_agy.py` uses them to check that zorua computes the same ones.
