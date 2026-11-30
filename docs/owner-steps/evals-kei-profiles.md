# Owner steps: CI evals on Kei model profiles

Owner decision (2026-11-29): every eval uses Kei model profiles and runs as
a Kei agent. CI evals run as the agent **Sandbox E2E**, on the dedicated
`kei-agent-evals-kei` runners. On those runners kei-proxy runs inside the
runner container and resolves each profile over its Unix socket
([Kei model profiles](../evals/README.md#kei-model-profiles-backend-kei)).

These steps need an owner or admin `kei login`, AWS credentials for the kei
account, cluster access, or a token that can push workflow files. Workers
cannot do them. Run them in order. No step prints a secret. The runtime
credential goes from `kei` straight into Secrets Manager.

**Open dependency: Kei ADR-051 (model credentials).** ADR-051
(HaikeiLabs/kei#1205) waits on the owner's choice of **No-key**, **Release**
or **Bot-release**. Under every option, the listings stop returning the model
key after a compatibility window: `credential` in `GET /v1/model-config` and
`api_key` in `kei-proxy model profile`. Today both eval runners (agentware's
kei backend and the skills runner) read the key from `GET /v1/model-config`.
That works on kei-proxy **0.12.2**, the version in the `agent-evals-1.1.0`
runner image, so these steps run as written now. What changes after the
window:

| Option | Gemini and Bedrock (`api_key`) profiles on the CI runners | Runner change |
|---|---|---|
| No-key | cannot run: the runtime never hands out a model key | none; only the keyless tailnet profiles (`sparks`, `pedrogpt-qwen`) keep running |
| Release | run, with the key from the audited `POST /v1/credentials:release` (model target) | the drafts agentware#375 and skills#182 (`8fca626`); a kei-proxy with model release (ADR-051 step 1, expected 0.13.0) in the runner image |
| Bot-release | as Release, but only if the setting is turned on for the Sandbox E2E installation | as Release, plus that setting |

The orchestrator has noted on HaikeiLabs/kei#1205 that the CI eval runner
(Sandbox E2E) and agentware-evals are consumers that need a key. The
credential-path changes stay on hold until the option is chosen.

What the steps depend on:

| Piece | Where |
|---|---|
| Eval runner `backend: kei` | agentware `1023f37` (merged) |
| Runner scale set, IRSA role, ExternalSecret | HaikeiLabs/kei PR "dedicated kei-agent-evals-kei scale set" (`infra/README.md`, "kei-agent-evals-kei runner") |
| Skills runner `backend: kei` | HaikeiLabs/skills PR "resolve skill-eval models from Kei model profiles" |
| CI matrix (`evals/model-profiles.yaml`) | this pull request |
| Workflow changes | local commits for you to push (step 9) |

The four CI profiles:

| Eval profile | Kei model profile | Profile id | Auth |
|---|---|---|---|
| `kei-gemini-flash` | `gemini-flash` | `0a77881f-7f20-4403-a7d4-880e5d4e8a11` | api_key |
| `kei-bedrock-qwen3-coder` | `qwen3-coder-480b` (two profiles have this name; use the Playground's) | `88389a10-a26f-4fec-b00a-c9a44811f527` | api_key |
| `kei-sparks-glm-5.3` | `sparks` (GLM-5.3-Flash on the Sparks) | look up in step 2 | none |
| `kei-pedrogpt-qwen3.8-27b` | `pedrogpt-qwen` (new, step 4) | created in step 4 | none |

## 1. Log in and find the Sandbox E2E agent

```sh
kei login
kei bot status --installation 1551ec0f-e4c0-451c-bf6d-a7d4ec3c5da7
kei bot agents list --installation 1551ec0f-e4c0-451c-bf6d-a7d4ec3c5da7
```

The status must be `pending` or `active`. Its last heartbeat was on
2026-10-06, from runtime 0.1.26, so step 6 rotates its credential. Set the
agent id and the installation's workspace from that output:

```sh
export SANDBOX_E2E_AGENT=<agent id from "kei bot agents list">
export SANDBOX_E2E_WORKSPACE=<workspace name from "kei bot status">
```

## 2. Check the existing profiles

```sh
kei model-profiles list
kei model-profiles get 0a77881f-7f20-4403-a7d4-880e5d4e8a11
kei model-profiles get 88389a10-a26f-4fec-b00a-c9a44811f527
```

- The `secret_ref` of both api_key profiles must be
  `kei/model-profiles/<profile id>`, because the runner's IRSA role can read
  only those two secrets. `secret_ref` is a reference, not the key. If one
  differs, tell the worker, who will fix the IAM resource in the kei PR.
- Find the GLM-5.3 profile on the Sparks. If its display name is not
  `sparks`, change `kei_model_profile` of `kei-sparks-glm-5.3` in
  `evals/model-profiles.yaml` to its name or id before merging.

```sh
export SPARKS_PROFILE=<id of the GLM-5.3 Sparks profile>
```

## 3. Serve pedrogpt over HTTPS on the tailnet

Kei model-profile endpoints must be `https`. pedrogpt's llama.cpp listens on
plain HTTP on port 8000, so on pedrogpt run:

```sh
sudo tailscale serve --bg --https=443 http://localhost:8000
tailscale serve status
```

The kei PR adds port 443 to the `pedrogpt` egress Service.

## 4. Create the pedrogpt Qwen profile

The endpoint is pedrogpt's MagicDNS name. It is resolved here so that no
tailnet hostname goes into this public repository:

```sh
PEDROGPT_HOST=$(tailscale status --json | jq -r '.Peer[] | select(.HostName == "pedrogpt") | .DNSName' | sed 's/\.$//')
curl -fsS "https://${PEDROGPT_HOST}/v1/models" | jq -r '.data[].id'   # must list qwen3.8-27b
kei model-profiles create --display-name pedrogpt-qwen \
  --endpoint "https://${PEDROGPT_HOST}/v1" \
  --default-model qwen3.8-27b \
  --auth-type none
kei model-profiles list | grep pedrogpt-qwen
export PEDROGPT_PROFILE=<id of pedrogpt-qwen from the list>
kei model-profiles test "$PEDROGPT_PROFILE"
```

Use `--auth-type none`: llama.cpp on pedrogpt takes no key. If you put a key
in front of it, use `--auth-type api_key`, which reads the key from stdin
(`<your secret-manager read> | kei model-profiles create ... --auth-type api_key`).
Never type the key on the command line.

## 5. Assign the four profiles to Sandbox E2E

Assign only the Playground's Bedrock profile (`88389a10`). The runner looks up
`qwen3-coder-480b` by name among the agent's profiles, so the name must be
unique there.

```sh
for profile in 0a77881f-7f20-4403-a7d4-880e5d4e8a11 88389a10-a26f-4fec-b00a-c9a44811f527 "$SPARKS_PROFILE" "$PEDROGPT_PROFILE"; do
  kei model-profiles assign "$profile" --agent "$SANDBOX_E2E_AGENT" --workspace "$SANDBOX_E2E_WORKSPACE"
done
kei model-profiles assignment --agent "$SANDBOX_E2E_AGENT" --workspace "$SANDBOX_E2E_WORKSPACE"
```

Leave out `--workspace` for organization-level profiles (`kei model-profiles
list` shows which). The assignment list must show exactly these four.

## 6. Rotate the Sandbox E2E credential into Secrets Manager

Rotation takes effect immediately and has no overlap window. Nothing else
uses this credential today: the installation has not sent a heartbeat since
2026-10-06. The token goes from `kei` straight into the secret. It is never
printed and never written to a file.

```sh
kei bot status --installation 1551ec0f-e4c0-451c-bf6d-a7d4ec3c5da7
# First time: create the secret from the rotated credential.
kei bot credential --installation 1551ec0f-e4c0-451c-bf6d-a7d4ec3c5da7 --rotate \
  | tr -d '\n' \
  | aws secretsmanager create-secret --region us-east-1 \
      --name kei/ci/agent-evals/sandbox-e2e-runtime-token \
      --description "Sandbox E2E runtime credential for the kei-agent-evals-kei runners" \
      --secret-string file:///dev/stdin --query ARN --output text
# Later rotations: put a new version instead.
# kei bot credential --installation 1551ec0f-e4c0-451c-bf6d-a7d4ec3c5da7 --rotate \
#   | tr -d '\n' \
#   | aws secretsmanager put-secret-value --region us-east-1 \
#       --secret-id kei/ci/agent-evals/sandbox-e2e-runtime-token \
#       --secret-string file:///dev/stdin --query VersionId --output text
```

If the bootstrap in step 8 reports no `workspace_id`, rotate again with
`--workspace "$SANDBOX_E2E_WORKSPACE"` (kei-credential-rotation).

## 7. The kei PR (merged)

HaikeiLabs/kei#1204 merged at `ca9adc8`, and every deploy job succeeded. They
deployed the IRSA role `kei-dev-agent-evals-kei-runner-role` (Terraform),
port 443 on the `pedrogpt` egress Service, and the `agent-evals-1.1.0` runner
image.

**The merge does not install the `kei-agent-evals-kei` scale set, and no
workflow does.** This is by design, not a failed deploy. "Deploy
kei-agent-evals runner" (`.github/workflows/deploy-agent-evals-runner.yaml`)
renders and upgrades only `kei-agent-evals` and `kei-agent-evals-qwen`; run
46340247944 on `ca9adc8` shows exactly those two. Like `kei-connector-sandbox`,
the new set is installed by hand in step 8, so rerunning the deploy workflow
does not add it. The order is:

1. step 6: the Sandbox E2E credential is in
   `kei/ci/agent-evals/sandbox-e2e-runtime-token` (without it the pods would
   start with no daemon, and every Kei job would report blocked);
2. step 8: apply the boundary, check `SecretSynced`, apply the models policy
   and `helm upgrade --install kei-agent-evals-kei`;
3. check: `kubectl -n arc-runners get autoscalingrunnerset kei-agent-evals-kei`
   and its listener in `arc-system`.

## 8. Install the kei-agent-evals-kei scale set

From the kei repository's `infra/` directory, as in `infra/README.md`,
"kei-agent-evals-kei runner":

```sh
kubectl apply -f github-actions-runner/agent-evals-kei-runner-boundary.yaml
kubectl -n arc-runners get externalsecret kei-ci-agent-evals-kei-runtime   # STATUS SecretSynced
(cd .. && CHART_VERSION=0.14.2 scripts/render-agent-evals-kei-runner.sh /tmp/kei-agent-evals-kei.yaml)
kubectl -n tailscale get svc -o json \
  -l tailscale.com/proxy-group=ts-egress,tailscale.com/parent-resource-ns=tailnet-egress > /tmp/ts-egress.json
SPARKS_URL=$(kei model-profiles get "$SPARKS_PROFILE" | awk '$1 == "endpoint:" { print $2 }')
(cd .. && POLICY_NAME=kei-agent-evals-kei-runner-models RUNNER_PROFILES=agent-evals-kei \
  MODEL_URLS="$SPARKS_URL https://${PEDROGPT_HOST}/v1" \
  scripts/agent-evals-model-egress-policy.sh /tmp/kei-agent-evals-kei.yaml \
    infra/manifests/tailnet/tailnet-dns-egress.yaml /tmp/ts-egress.json) | kubectl apply -f -
helm upgrade --install kei-agent-evals-kei \
  --namespace arc-runners \
  --version 0.14.2 \
  --values github-actions-runner/agent-evals-kei-runner-values.yaml \
  oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set
```

If `kei model-profiles get` prints the endpoint under a different label, set
`SPARKS_URL` to the Sparks profile's endpoint by hand. The policy script
refuses a URL whose host has no egress Service, or whose port that Service
does not map.

Check one runner pod once a job starts it:

```sh
kubectl -n arc-runners logs -l haikei.io/runner-profile=agent-evals-kei --tail=20 | grep '^kei-proxy\|workspace_id'
```

The log must show `kei-proxy: serving on ...` and a non-null `workspace_id`.

## 9. Push the workflow commits

Workers cannot push `.github/workflows`. Push the prepared commits with your
own credentials after the PRs above have merged.

**agentware.** The commit is on the local branch
`ci/evals-kei-matrix-workflow` in the worker checkout, rebuilt on main after
the profiles change merged. It contains `.github/workflows/agent-evals.yaml` with:
- `EVAL_PROFILES`: the four `kei-*` profiles;
- kei profiles routed to `kei-agent-evals-kei`;
- a probe that checks the in-container daemon (`KEI_RUNTIME_SOCKET_PATH`
  `/readyz`) instead of `base_url_env` for a `backend: kei` profile;
- the module path fix (`-m haikeilabs.agentware.evals.main`);
- `EVAL_RUNNER_REF` set to `1023f37bb662d18734136f374a57bce05a626034`.

```sh
cd /Users/soypete/code/haikei/Agentware-wt/ev-kei-profiles
git fetch https://github.com/HaikeiLabs/agentware.git main
git log --oneline -2 ci/evals-kei-matrix-workflow           # top: ci(evals): run the gate on the four Kei profiles ...
git diff FETCH_HEAD ci/evals-kei-matrix-workflow --stat     # only .github/workflows/agent-evals.yaml
git push https://github.com/HaikeiLabs/agentware.git ci/evals-kei-matrix-workflow
gh pr create -R HaikeiLabs/agentware --base main --head ci/evals-kei-matrix-workflow --fill
```

**skills.** The worker prepares this commit once the skills runner PR has
merged, because `EVAL_RUNNER_REF` must be that merge commit. Its push
commands follow the same pattern in the skills worktree
(`/Users/soypete/code/haikei/haikei-skills-wt/ev-kei-skills`, branch
`feat/evals-kei-ci-matrix`). The worker asks for this on the pull request.

## 10. Verify

```sh
gh workflow run agent-evals.yaml -R HaikeiLabs/agentware
gh run list -R HaikeiLabs/agentware --workflow agent-evals.yaml --limit 1
```

Each `eval (kei-* n/m)` job must run on `kei-agent-evals-kei`, and its probe
must log `kei-proxy serve at $KEI_RUNTIME_SOCKET_PATH answers`. The runner
must print `=== kei-<profile> (<model>) ...`. A job that reports "blocked"
names the cause (profile not assigned, `credential_unavailable`, daemon down)
and never shows the key or the token.

## Rollback

Set `EVAL_PROFILES` back to `["glm-5.3-flash", "qwen3.8-27b"]`. The native
profiles and the `kei-agent-evals` / `kei-agent-evals-qwen` runners are
unchanged. Then remove the new release with
`helm uninstall kei-agent-evals-kei -n arc-runners`.
