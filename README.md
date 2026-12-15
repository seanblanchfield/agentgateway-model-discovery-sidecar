# Upstream model discovery for agentgateway

A small sidecar for standalone agentgateway **v1.8.1**. Agentgateway's `/v1/models` expands wildcard routes using its local catalog; it doesn't poll upstreams. This script fetches upstream model inventories through private agentgateway routes and writes a watched catalog overlay. Clients get concrete IDs through the usual `/v1/models` API, while upstream keys stay in agentgateway. No extra inference proxy, dependencies, Docker socket, or admin API.

This is a workaround for [agentgateway#3602](https://github.com/agentgateway/agentgateway/issues/3602). Keep your wildcard routes; remove the sidecar and its catalog and inventory routes when native discovery meets your needs.

## 1. Give the sidecar a private inventory endpoint

In the example below, `example` is the **name of an existing shared Custom LLM provider**, `api.example.com` is a placeholder, and `EXAMPLE_API_KEY` is the same container environment variable you already use for inference. Merge these entries into your existing standalone config; don't replace the file. Repeat the route for each provider. Adapt the host, path, TLS, and auth to the actual upstream (local HTTP Ollama typically needs neither `backendTLS` nor `backendAuth`).

```yaml
gateways:
  model-inventory:
    port: 4001

routes:
  - name: inventory-example
    gateways: model-inventory
    matches:
      - method: GET
        path: {exact: /upstream/example/v1/models}
    policies:
      urlRewrite:
        authority: {full: api.example.com}
        path: {full: /v1/models}
    backends:
      - host: api.example.com:443
        policies:
          backendTLS: {}
          backendAuth: {key: "$EXAMPLE_API_KEY"}
```

Keep the listener on a trusted Docker network: **don't publish port 4001 or route it through your reverse proxy**. The main LLM auth policy doesn't protect these HTTP routes. For defense in depth, add strict `apiKey` auth under `gateways.model-inventory` with a dedicated `keyHash`, and pass its raw value as `DISCOVERY_API_KEY` to the sidecar. Keep the inventory destination fixed and the method/path exact. If an upstream accepts alternate credential headers, strip those with the backend's `requestHeaderModifier.remove`.

A `SYNC_PROVIDERS` name is both the inventory URL segment and the catalog's provider key. For a shared Custom provider, the key defaults to the provider reference name unless `providerOverride` is set. Built-in providers use their catalog key (e.g. `ollama`). Keep `llm.discovery` at `catalog` (default) and use an invertible prefix strip on each namespaced wildcard, e.g. `llmRequest.model.stripPrefix("example/")` on `example/*`. The script preserves native model IDs; agentgateway adds the client-facing prefixes when listing them.

## 2. Run the sidecar

Add this service to the gateway's Compose project. Create `./catalog` first and make it writable by UID/GID `65532:65532` (the Dockerfile's user). Also mount that **same directory** into the gateway at `/config/catalog`, read-only if it's a separate mount. Mount the directory, not a single file, so atomic replacements are visible. The `build` path below assumes the three files are in `./sidecar` relative to the Compose file.

```yaml
services:
  catalog-sync:
    build: ./sidecar
    restart: unless-stopped
    environment:
      GATEWAY_URL: http://agentgateway:4001
      SYNC_PROVIDERS: example,ollama
      DISCOVERY_API_KEY: ${DISCOVERY_API_KEY:-}
    volumes:
      - ./catalog:/catalog
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
```

Use the gateway's actual Compose service name in `GATEWAY_URL`. Build, preview, then do a one-shot write:

```sh
docker compose build catalog-sync
docker compose run --rm catalog-sync --dry-run
docker compose run --rm catalog-sync
```

Now add the generated file to the gateway config, keeping any existing catalog sources. **If you use the UI's Refresh base costs button, its first configured file must be a separate base-cost file**, not the discovery overlay. In this example `base-costs.json` is an existing, readable base catalog; the first line can be omitted if you rely on the built-in catalog and don't use that button.

```yaml
config:
  modelCatalog:
    - file: /config/catalog/base-costs.json
    - file: /config/catalog/discovered-models.json
```

Start daily refresh with `docker compose up -d catalog-sync`. It runs at startup and then every 24 hours (`SYNC_INTERVAL_SECONDS` overrides the interval). Verify concrete IDs with `GET /v1/models` using a normal LLM client key. Agentgateway watches the file; subsequent refreshes don't restart it. **LLM → Models** still shows routing rules such as `example/*`, not one row per discovered model.

## Behavior and limits

- Optional `/catalog/filters.json`, e.g. `{"example":{"include":["*"],"exclude":["experimental-*"]}}`. Filters match native IDs and affect discovery, **not inference authorization**. Use gateway key scope to enforce access. `CATALOG_PATH` and `FILTERS_PATH` override file locations.
- Failed, empty, or recognizably paginated responses keep that provider's previous list. Successful providers can update independently, and a successful nonempty list removes stale IDs. Pagination isn't implemented. A one-shot run exits `1` after a provider failure (even if others updated), or `2` for configuration/write errors. `--dry-run` writes nothing. Unchanged catalogs aren't rewritten.
- The generated overlay contains inventory, not pricing. The script refuses to overwrite a file with pricing or other foreign catalog entries. If **Refresh base costs** overwrites the overlay, move it aside, configure the separate base file first, and run a one-shot sync again. Back up and reset the generated file if removing a provider from `SYNC_PROVIDERS`.
