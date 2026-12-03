# How to Deploy a Python-Based App in the Sandbox

A follow-up to [How to Start: Create a Simple App in the Sandbox](how-to-start-to-create-a-simple-app-in-sandbox.md),
for apps that are more than a static site: real Python/OS dependencies baked into
the image, a storage decision (ephemeral vs persistent), and going through a
branch + PR instead of pushing straight to `main`.

Worked example: `go-worldpop-explorer`, a single-file Python app (stdlib
`http.server` + `rasterio`/`numpy`) that shows WorldPop sex/age population inside
district bounding boxes of recent IFRC GO emergencies. Code lives in
[apps/go-worldpop-explorer](../apps/go-worldpop-explorer), deployment config in
[go-worldpop-explorer.yaml](../base-infrastructure/argocd/applications/go-worldpop-explorer.yaml).

Everything in the basic walkthrough still applies (ArgoCD app-of-apps watching the
repo, the `raw` Helm chart pattern, `IngressRoute` instead of `Ingress`, etc.) —
this doc only covers what's different for an app like this.

## 1. Write the app and its Dockerfile

Unlike a static site, the image needs a real dependency stack. Install OS packages
and Python packages explicitly, and bind to `0.0.0.0` (the default `127.0.0.1` a
script binds to for local use is unreachable from outside the container):

```dockerfile
# apps/go-worldpop-explorer/Dockerfile
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

# rasterio's wheel bundles its own GDAL but still dynamically links libexpat,
# which python:3.12-slim doesn't ship.
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir rasterio numpy

COPY go_worldpop_explorer.py .

EXPOSE 8765
ENTRYPOINT ["python", "go_worldpop_explorer.py"]
CMD ["--host", "0.0.0.0", "--no-browser", \
     "--data-dir", "/data/worldpop_rasters", "--cache", "/data/go_worldpop_cache.json"]
```

## 2. Decide on storage: ephemeral or persistent

If the app downloads/caches data at runtime (here: WorldPop rasters and a
box-result cache under `/data`), decide up front whether that needs to survive a
pod restart:

- **Ephemeral (simplest)** — do nothing. `/data` lives in the container's
  writable layer, and is gone on every restart/redeploy (re-downloaded/recomputed
  on demand). Fine for a sandbox/demo app where that cost is acceptable — this is
  what `go-worldpop-explorer` uses.
- **Persistent** — add a `PersistentVolumeClaim` and mount it at `/data`. The
  cluster has several Azure Disk storage classes (`default`, `managed-csi`,
  `managed-csi-premium`, ...; `kubectl get storageclass` lists them) and
  `azurefile-csi` ones for `ReadWriteMany`. Add alongside the other `resources` in
  the `raw` chart:

  ```yaml
            - apiVersion: v1
              kind: PersistentVolumeClaim
              metadata:
                name: go-worldpop-explorer
                namespace: go-worldpop-explorer
              spec:
                accessModes: [ReadWriteOnce]
                storageClassName: default
                resources:
                  requests:
                    storage: 5Gi
  ```

  then add a `volumeMounts`/`volumes` pair on the `Deployment`'s container and pod
  spec pointing at `/data`. Note `replicas` must stay `1` with `ReadWriteOnce`.

## 3. Build and push the image

Same as the basic walkthrough:

```bash
az acr build --registry IfrcgoPlaygroundContainerRegistry --image go-worldpop-explorer:latest apps/go-worldpop-explorer/
```

If `az` reports an expired/refresh token, run `az login --scope https://management.core.windows.net//.default`
first.

## 4. Create the ArgoCD Application manifest

Same `raw`-chart pattern as the basic walkthrough, with two additions worth
calling out for a heavier app: explicit `resources` requests/limits (a static
nginx site barely needs any; a Python app doing raster I/O benefits from a
floor/ceiling so it doesn't starve or crowd out other pods on the shared node),
and the container port matching whatever the app actually listens on (`8765`
here, not `80`):

```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
metadata:
  name: go-worldpop-explorer
  namespace: argocd
  finalizers:
    - resources-finalizer.argocd.argoproj.io
spec:
  project: default
  source:
    repoURL: ghcr.io/toggle-corp/helm-charts
    chart: raw
    targetRevision: v0.1.0
    helm:
      valuesObject:
        resources:
          - apiVersion: apps/v1
            kind: Deployment
            metadata:
              name: go-worldpop-explorer
              namespace: go-worldpop-explorer
            spec:
              replicas: 1
              selector:
                matchLabels:
                  app: go-worldpop-explorer
              template:
                metadata:
                  labels:
                    app: go-worldpop-explorer
                spec:
                  containers:
                    - name: go-worldpop-explorer
                      image: ifrcgoplaygroundcontainerregistry.azurecr.io/go-worldpop-explorer:latest
                      ports:
                        - containerPort: 8765
                      resources:
                        requests:
                          cpu: 100m
                          memory: 256Mi
                        limits:
                          cpu: "1"
                          memory: 1Gi

          - apiVersion: v1
            kind: Service
            metadata:
              name: go-worldpop-explorer
              namespace: go-worldpop-explorer
            spec:
              selector:
                app: go-worldpop-explorer
              ports:
                - port: 8765
                  targetPort: 8765

          - apiVersion: traefik.io/v1alpha1
            kind: IngressRoute
            metadata:
              name: go-worldpop-explorer
              namespace: go-worldpop-explorer
            spec:
              entryPoints:
                - websecure
              routes:
                - match: Host(`go-worldpop-explorer.ifrc.org`)
                  kind: Rule
                  services:
                    - name: go-worldpop-explorer
                      port: 8765
              tls:
                secretName: go-worldpop-explorer-helm-secret-cert
  destination:
    server: https://kubernetes.default.svc
    namespace: go-worldpop-explorer
  syncPolicy:
    automated:
      prune: true
      selfHeal: true
    syncOptions:
      - CreateNamespace=true
```

## 5. Add TLS

Same as the basic walkthrough: Traefik needs a TLS secret to terminate HTTPS for
the host. Quick/manual — create the secret directly from a cert/key pair and
reference it in the `IngressRoute`:

```bash
S=go-worldpop-explorer-helm-secret-cert; N=go-worldpop-explorer
kubectl create namespace "$N"   # if CreateNamespace=true hasn't run yet
kubectl create secret tls "$S" --cert=crt --key=key -n "$N"
```

```yaml
              # In the IngressRoute spec, instead of tls: {}
              tls:
                secretName: go-worldpop-explorer-helm-secret-cert
```

This needs to be redone by hand whenever the cert is renewed.

## 6. Point DNS at Traefik

Same target as the basic walkthrough — a `CNAME` to `ifrcgo-aks-playground.ifrc.org`
in the `ifrc.org` Azure zone. If you don't have write access to that DNS zone
yourself, file a ticket with whoever manages it instead of waiting on it to start
testing: find the ingress IP once (`dig +short ifrcgo-aks-playground.ifrc.org`)
and add a temporary local override while the ticket is pending:

```
# /etc/hosts
51.137.87.107  go-worldpop-explorer.ifrc.org
```

Swap it for the real `CNAME` once the ticket is done; nothing else in the setup
needs to change.

## 7. Use a branch + PR instead of pushing straight to `main`

The basic walkthrough pushes straight to `main`. For anything non-trivial, use a
branch and PR instead — `app-of-apps` only watches `main`, so nothing deploys
until it's merged, which gives you a review point before the new `Application`
goes live:

```bash
git checkout -b <branch-name> origin/main
# add apps/<name>/ and base-infrastructure/argocd/applications/<name>.yaml
git add -A && git commit -m "Add <name> sandbox app"
git push -u origin <branch-name>
# open the PR from the URL git prints, or: gh pr create
```

Do steps 2 (image build) and 5 (TLS secret) ahead of the merge if you can —
namespace/secret/image are cluster state, independent of git, so having them
ready means the app comes up `Synced`/`Healthy` on the first sync right after
merge, instead of `ImagePullBackOff` or a missing-secret error.

## 8. Let ArgoCD pick it up

Same as the basic walkthrough: once the PR is merged to `main`, `app-of-apps`
picks up the new file under `applications/` on its own — no extra registration
step.

## 9. Verify

```bash
kubectl get applications -n argocd go-worldpop-explorer
kubectl get pods -n go-worldpop-explorer
curl -I https://go-worldpop-explorer.ifrc.org
```

While DNS is still pending (step 6), test through the `/etc/hosts` override, or
without editing it at all:

```bash
curl -I --resolve go-worldpop-explorer.ifrc.org:443:51.137.87.107 https://go-worldpop-explorer.ifrc.org/
```

## 10. Updating the app after a code change

Same as the basic walkthrough: rebuild/push the same `:latest` tag, then force a
rollout, since neither ArgoCD nor Kubernetes sees the tag string change on its own:

```bash
az acr build --registry IfrcgoPlaygroundContainerRegistry --image go-worldpop-explorer:latest apps/go-worldpop-explorer/
kubectl rollout restart deployment/go-worldpop-explorer -n go-worldpop-explorer
kubectl rollout status deployment/go-worldpop-explorer -n go-worldpop-explorer
```

Or switch to a per-commit image tag (e.g. the git SHA) and bump the `image:` line
in the `Application` manifest on each change, so the manifest diff itself is what
triggers ArgoCD — no manual `rollout restart` needed.

## 11. Retiring an app later

Same as the basic walkthrough: move the `Application` manifest from
`applications/` to `archived/` rather than deleting it, so `app-of-apps` prunes
everything that `Application` manages (Deployment, Service, IngressRoute,
namespace) while the manifest itself stays recoverable in git history.

Two extra things this setup leaves behind that `app-of-apps` doesn't know about
and won't clean up on its own:

- the TLS secret (step 5) — it dies with the namespace once ArgoCD prunes it,
  nothing extra to do;
- the DNS `CNAME` (step 6) — file a ticket to remove it too, if it was pointed
  at a hostname nothing else uses.
