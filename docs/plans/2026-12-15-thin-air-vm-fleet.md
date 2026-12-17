# Project Thin Air: VMs from nothing, the end of devbox

Draft, 2026-12-15, revised overnight into 16 Dec (see [Overnight v2](#overnight-v2-what-changed-after-the-research) at the bottom; where it disagrees with earlier sections, v2 wins). Planning only. Nothing on the cluster, Proxmox or devbox was changed to write this.
For review on 2026-12-16. The council's opinions are in [Council](#council) at the bottom.

## TL;DR

1. **The fleet isn't broken.** alpha-0, beta-0, gamma-0 and cliproxy are all `Running` (up 5d20h).
   What broke is the Mac desktop's *stored credentials* for each environment (see the Act 0 findings
   below: a token-refresh desync on 7 Dec, **not** a session TTL). The cliproxy logs show no auth errors in the
   last 24h, so the Claude-login failure from 22 Nov doesn't look like it's back. Re-pairing takes
   about 5 minutes. *Confirm with one real agent session after re-pairing*; I didn't re-pair
   anything.
2. **The "VMs in containers" idea already exists in Kubernetes.** It is called
   [Kata Containers](https://katacontainers.io/): a pod whose containers run inside a tiny
   per-pod VM, selected with one line (`runtimeClassName: kata`). Docker Sandboxes is the same
   idea built for laptops. Only its *Sandbox Kit spec* is Apache-2.0; the runtime's licence is
   unclear. So: **don't fork Docker. Run Kata on Talos and, if it proves useful, speak the
   Sandbox Kit spec on top.**
3. **It's physically possible today.** `/dev/kvm` is present inside the Talos VM. The `vmx` CPU
   flag is exposed, the Proxmox CPU type is `host` and the host has `nested=Y`. Nested VMs will
   run.
4. **Devbox sits on the same physical box as Talos (DL360).** Deleting it frees 8 vCPU, 48 GiB
   RAM and, most usefully, about 430 GB on a ZFS pool that is **88% full**. CPU isn't the
   constraint: the cluster idles at 12% CPU and 24% RAM. **Disk is.**
5. **Two of your asks are reversed in this draft. Your call.** All four council models and I
   advise (a) keeping alpha, beta and gamma as pods, with at most a gamma canary in a microVM,
   and (b) *not* growing the Talos VM with devbox's CPU and RAM. The as-asked versions are costed
   in Phase 2 and Phase 4 if you still want them.
6. **Fix the floor before building the tower.** That means a single-node control plane, failing
   volsync backups, a ZFS pool at 88%, a devbox disk at 96% and a gpu-worker that has vanished.
   Phase 0 deals with these.

## What I read your message as

| You said | I read it as | Plan's answer after the council |
|---|---|---|
| "docker now has vm in containers, fork that and put it in kubernetes" | Run agent workloads in microVMs inside k8s | ✅ Yes, using Kata (+ KubeVirt where a full VM is needed). ❌ No literal fork. |
| "keep t3 fleet, change it for these fixed vms" | alpha/beta/gamma stay long-lived, each a microVM | ⚠️ **Reversed:** keep them as pods; gamma canary only (Phase 2) |
| "get rid of devbox" | Decommission Proxmox VM 102 after its workloads move | ✅ Yes (Phase 4) |
| "allocate those resources to talos" | Grow VM 106 (`main`) with devbox's CPU, RAM and disk | ⚠️ **Reversed for CPU/RAM**; the disk yes. Spend the CPU/RAM on a *second* Talos worker (Phase 4). |
| "create vms out the air for deployments, and then stop them" | On-demand per-branch/per-agent **preview environments** with a URL and TTL | ✅ Yes, the core of the plan (Phase 3) |

If I've misread any row, only that phase changes.

## Ground truth (checked tonight, read-only)

**DL360 (192.168.1.100)**: 48 threads, 251 GiB RAM (198 used). ZFS `VM-Pool` is 1.18 TB, **88% used**.
- VM 106 `main` (Talos, the whole cluster): 2×16 = 32 vCPU, 128 GiB, cpu=host
- VM 102 `devbox`: 8 vCPU, 48 GiB, 430 GB disk (**96% full inside**)
- VM 101 `hermes-agent`: 8 GiB. VM 109 `ninja-win11-bltest`: stopped.

**DL380 (192.168.1.150)**: 40 threads, 157 GiB RAM (123 used).
- VM 100 TrueNAS (96 GiB) and VM 105 HAOS.
- **No gpu-worker VM exists.** talconfig still declares `gpu-worker` (192.168.1.86), which is down.

**Cluster**: Talos v1.14.8, k8s v1.37.4, containerd 2.3.8, Cilium, Flux, Envoy Gateway. One node is
the control plane *and* the only worker. The only extension is qemu-guest-agent. There are no
RuntimeClasses and no KubeVirt.

**Devbox is actually running:**
- Docker:
  - `inbi-agent41..45` (Postgres 16 + MinIO each)
  - `neatplan-dev`, `-ui-1..3` and `-probe` on `t3-dev-sandbox:pw-1.61.0`, plus their Postgres
  - `vma-dev-pr125-pg` and `cc-demo-pg`
  - `sol-inkscape`
- Host services: Postgres 18, Samba, NFS server, Tailscale, and the Envoy front proxy behind `np.iacob.uk`.
- Disk: 282 GB in `/home/andrei`, 33 GB in `/srv/code-repos` and 60 GB in `/var/lib` (Docker).

> Look at that list again. `inbi-agent41..45` and `vma-dev-pr125` are **ephemeral
> per-agent/per-PR environments, managed by hand**. You are already doing "VMs out of thin air".
> They just live in Docker on a pet VM with a full disk, and nothing ever cleans them up. Thin Air
> is that same pattern, made automatic and isolated, with a URL and a TTL.

## Target architecture

```
 T3 clients (Mac / web / phone)
        │  pairing (long TTL + documented re-pair)
        ▼
 ┌──────────────────── Talos node "main" (VM 106, same size) [+ preview worker later] ───┐
 │  RuntimeClass kata  (Kata Containers + QEMU via Talos extension, nested KVM)          │
 │                                                                                       │
 │  code/ alpha-0  beta-0  gamma-0      ← fixed T3 workers, stay plain pods              │
 │        │  (gamma optionally on kata as a canary); sudo dropped, egress default-deny   │
 │        │  PVCs unchanged: /home/t3, /workspace; untrusted runs go to previews ↓      │
 │        └──► cliproxy (plain pod)  ← provider logins stay central, never in the VMs   │
 │                                                                                       │
 │  thinair/ controller  ← watches Preview CRs                                           │
 │        └──► preview-<repo>-<branch>/  namespace per env                              │
 │              app pod (kata) + postgres + minio (plain pods)                           │
 │              HTTPRoute  <branch>.<repo>.preview.iacob.uk  → envoy-internal            │
 │              TTL / idle-to-zero / destroy on merge                                    │
 │                                                                                       │
 │  (optional) KubeVirt  ← full-fat VMs: Windows test boxes, anything needing a whole OS │
 └───────────────────────────────────────────────────────────────────────────────────────┘
```

### Runtime choice

| Option | Verdict | Why |
|---|---|---|
| Fork Docker Sandboxes runtime | ❌ | The licence is unclear (only the spec is Apache-2.0). Its VMM is tuned for laptops, and we'd own a fork forever. |
| **Kata Containers** | ✅ primary | It's "VMs in containers" that speaks the Kubernetes pod API. One field per workload, and PVCs, Services and HTTPRoutes keep working. Talos ships an official `kata-containers` extension. Per the extension's repo it registers **`kata` (Cloud Hypervisor)** and **`kata-qemu` (QEMU, can nest further)**. The council's "QEMU-only" claim came from an out-of-date blog post. There's no Firecracker. |
| KubeVirt | ✅ secondary, later | For real VMs with a full OS and a disk image. It's heavier and overkill for previews, but good for "spin up a Win11 box to test the NinjaOne agent". |
| Firecracker directly / own operator | ❌ for now | It means reinventing Kata. Revisit only if snapshot/restore speed becomes the bottleneck. |
| Implement Sandbox Kit spec | 🤔 Phase 5 | Expose our previews behind the open spec so any agent harness can request a sandbox. Do this only once the spec is stable and has CNCF governance. |

## Phases (each ends in a gate)

### Phase 0: Unbreak and stabilise (day 1, before anything new)
- [ ] Re-pair alpha, beta, gamma (and devbox, while it lives) in T3 → Settings → Connections.
  A TTL change doesn't help: sessions already slide (see the Act 0 findings).
- [ ] Find out why the volsync backups for cliproxy, beta and gamma are failing (seen on 24 Nov).
  **No migration happens without green backups.**
- [ ] Take an etcd snapshot (`talosctl etcd snapshot`) and copy it off-node. Also copy off the
  Proxmox vzdump of VM 106.
- [ ] Decide what happens to gpu-worker. Either rebuild it, or remove it from `talconfig.yaml` so
  config matches reality.
- [ ] Get ZFS `VM-Pool` below 80% (≈90 GB to free). Checked tonight, there's **nothing to prune:**
  - No snapshots worth anything (one 311 MB).
  - `vm-archive` is NFS, not this pool.
  - The pool is full because the zvols are **thick-provisioned**. VM 106 uses 406 GB but
    references 295 GB. Devbox uses 437 GB but references 258 GB.

  Real levers:
  1. Destroy stopped VM 109 `ninja-win11-bltest` (61 GB) if it's done with.
  2. Thin-provision the big zvols (`refreservation=none`, Proxmox "thin provision"). That frees
     up to about 290 GB, but the pool becomes overcommitted, so add a pool-capacity alert at the
     same time.
  3. Pull devbox evacuation (Phase 4's `/home` audit) forward.
- **Gate:** fleet in use again, backups green, a restore drill passes for one PVC, ZFS < 80%.

### Phase 1: Kata on Talos (one maintenance window)
- [ ] Build a new Image Factory schematic: qemu-guest-agent + `kata-containers` (+ `nvidia-*` if
  the GPU comes back). Pin the hash in `talconfig.yaml`.
- [ ] `talosctl upgrade` to the new installer. **This reboots the only node, so the whole homelab
  is down for about 5–10 minutes.** Do it at night. Rollback is `talosctl rollback`.
- [ ] Add `RuntimeClass kata` (handler `kata`, plus `overhead` so the scheduler counts VM memory)
  via Flux under `kubernetes/apps/kube-system/kata/`.
- [ ] Smoke test: a busybox pod with `runtimeClassName: kata` gives `uname -r` ≠ host kernel; and
  `dockerd` starts inside a Kata pod with no `privileged: true`.
- [ ] Council caveats to verify in the smoke test:
  - Kata reportedly rejects Cilium's `netkit` datapath. homeops sets no `datapathMode`, so we
    should be on the default `veth` and need **no Cilium change**. Confirm with
    `cilium config view | grep datapath` before the window.
  - Docker inside Kata stacks OverlayFS on virtiofs, which falls back to `vfs` (slow, huge). Give
    `/var/lib/docker` its own **block-mode PVC** (`volumeMode: Block`, formatted ext4 inside the
    guest).
- **Gate:** smoke test green; Cilium networking and NFS/hostpath PVCs work from inside Kata
  pods; `docker info` inside Kata shows `overlay2`.

### Phase 2: Fleet into microVMs (**optional**, gamma canary only)
> Council: 4/4 say **don't convert the fleet wholesale**. A VM doesn't fix pairing or logins.
> It pins memory (3 × 24 GiB = 72 GiB hard-reserved on a node using about 30 GiB) and adds
> nested-nested I/O on the sqlite and git PVCs. The fleet stays as pods. Untrusted execution
> moves out to Thin Air (Phase 3). Only gamma gets tried under Kata, and alpha and beta follow
> only if gamma's week of numbers says so. Cheap hardening meanwhile: drop passwordless sudo and
> add default-deny egress (cliproxy, registries, git only).
- [ ] Canary: gamma only. Add `runtimeClassName: kata` to `defaultPodOptions`. Kata sizes the
  guest from the pod's *limits* and reserves that memory up front, so drop gamma's limit from
  24 GiB to measured peak + headroom (probably 8–12 GiB) first.
- *As-asked variant (all three on Kata):* about 72 GiB pinned at today's limits, or 30–36 GiB
  after right-sizing. That fits the 128 GiB node, but it's a lot of RAM spent on isolation for
  three trusted, long-lived workers.
- [ ] Inside gamma, check that t3-serve, the claude/codex/opencode CLIs, Chromium MCP, worktrees
  and `docker build` all work. Confirm cliproxy is reachable at
  `cliproxy.code.svc.cluster.local:8317`.
- [ ] Soak for a week. Benchmark sqlite and `git status` on a big worktree, plus a `docker build`,
  against beta (still a pod). Decide on alpha and beta from the numbers.
- [ ] Make the pairing and provider-login story explicit. The VMs are fixed (StatefulSet + PVC),
  so `/home/t3` survives as it does today. Nothing new there. The win is that agents get real
  Docker and a separate kernel.
- **Gate:** gamma on Kata with no workflow regression, a rollback (remove one line) tested
  once, and an explicit yes or no on alpha and beta.

### Phase 3: Thin Air previews ("VMs out of the air")
- [ ] **v0, no controller:** a Helm chart `thinair-preview` that takes values (repo, branch, image,
  db seed) and produces a namespace with the app in a `kata` pod and Postgres + MinIO as ordinary pods (council split: isolate the untrusted code, not the databases), plus an
  HTTPRoute `<branch>.<repo>.preview.iacob.uk` on `envoy-internal`. Wildcard DNS goes through
  k8s-gateway; there's a wildcard cert already or one is added with cert-manager.
- [ ] Add a `thinair up|down|ls` CLI baked into the T3 worker image, so an **agent can say "spin me
  up a preview" by itself**. RBAC allows a fleet service account to create only in `preview-*`
  namespaces, with a ResourceQuota on each.
- [ ] Lifecycle:
  - `thinair.io/ttl` label, default 24h.
  - A CronJob reaper deletes expired envs.
  - Idle-to-zero via scale-to-0 + wake-on-request (KEDA HTTP add-on, or a tiny Envoy ext_proc
    "waking up…" page).
- [ ] Data: seed Postgres from a dump stored on TrueNAS NFS. That is fast enough at this size.
  Snapshot-clone later: openebs-hostpath can't snapshot, so it needs ZFS-LocalPV or similar.
- [ ] **v1:** replace the chart with a `Preview` CRD + controller. A git push webhook (Forgejo or
  GitHub) creates it, and merge/close deletes it.
- **Gate:** inbi and neatplan previews run on Thin Air with the same result as their devbox
  equivalents.

### Phase 4: Devbox exit
Migrate in this order, then freeze devbox read-only for 2 weeks, then delete VM 102.

| Devbox thing | Goes to |
|---|---|
| `inbi-agent4x` pg+minio stacks, `vma-dev-pr125-pg`, `cc-demo-pg` | Thin Air previews (Phase 3) |
| `neatplan-dev`/`-ui-*`/`-probe` + `np.iacob.uk` front proxy | Thin Air preview + an HTTPRoute (retire `devbox-apps.yaml` EndpointSlice) |
| Host Postgres 18 | CloudNativePG cluster in `databases/` (or retire it if nothing needs it; check its DB list) |
| Samba / NFS exports | TrueNAS (already the file server) |
| `/srv/code-repos` (33 GB) | Fleet `/workspace` PVCs |
| `/home/andrei` (282 GB) | **Audit before moving.** It's probably caches, `node_modules` and old worktrees. Archive what's valuable to TrueNAS and drop the rest. |
| Tailscale node | **Find out what uses it first.** Devbox has live peers, and tonight's `qm list` shows no WireGuard VMs (the May notes had them), so don't assume another path covers it |
| `sol-inkscape` | A preview or a one-off Kata pod |

**Changed after the council (all four independently advised against it):** don't pour devbox's 8 vCPU and
48 GiB into VM 106. The node idles at 12% CPU and 24% RAM, and a bigger single VM only makes the
single point of failure bigger. **The prize is the disk.** Return the ~430 GB to `VM-Pool`
(88% → roughly 52–55%). Leave the CPU and RAM as host headroom for now, then spend it in one of
two ways:
- **Astra:** a second *tainted* Talos worker on DL360, used only for Thin Air previews. Preview
  churn can never starve the control plane, and the main node can be maintained on its own.
- **Fable and Gemini:** a Talos worker on DL380, which has about 34 GiB free and is where
  gpu-worker was meant to live. It gives a second physical failure domain for workloads.

*As-asked variant:* grow VM 106 to 40 vCPU / about 168 GiB. It's a cheap, reversible Proxmox
edit plus a reboot. It buys headroom you don't currently need and doesn't change the single
point of failure.

**How the freed disk actually reaches workloads:** preview PVCs on openebs-hostpath live on VM 106's own 400 GB disk.
Pool space freed by devbox helps only if that disk is grown, a second disk is attached for
`/var/openebs`, or previews use a TrueNAS-backed CSI (Phase 5.5). Pick one in Phase 3.

Either way, it's a **worker, not a control-plane node**. Two etcd members are *worse* than one,
because zero failures are tolerated and either one going down stops the cluster. Real control-plane
HA needs three voters (Phase 5.4).
- **Gate:** 14 days with devbox powered off and nothing broken. Then `qm destroy 102`.

### Phase 5: The 10,000× layer (stretch, opinionated)
1. **Warm pool + snapshot restore:** keep N paused microVMs pre-booted with the T3 image, so a
   new preview, *or a new fleet worker*, attaches in about a second. Move to Firecracker/CH
   snapshots only if Kata cold start (about 1–2 s) actually hurts.
2. **Elastic fleet:** alpha/beta/gamma stop being three pets. A `FleetWorker` is created per T3
   thread or project and hibernates to its PVC when idle. The fixed three become the floor, not
   the ceiling.
3. **Sandbox Kit endpoint:** expose `thinair` behind the open Sandbox Kit spec. Then Claude Code,
   Codex or anything else can ask *your* cluster for a sandbox instead of a cloud one.
4. **Kubernetes becomes the hypervisor:** reinstall both DL360 and DL380 as **bare-metal Talos**.
   Add a third small control-plane node, which ends the single-node control plane. Run TrueNAS,
   HAOS, hermes-agent and Windows test boxes as KubeVirt VMs, and retire Proxmox entirely. This is the craziest
   item and the largest. It is also the only one that fixes the single point of failure. Treat it
   as a separate project with its own plan.
5. **Instant ZFS-clone environments** (Fable and Gemini, independently): put TrueNAS ZFS behind
   `democratic-csi` over the 10G p2p link. Every preview then gets a zero-byte CoW clone of a
   scrubbed Postgres and a warm build-cache volume in seconds, and teardown is just deleting the
   clone. This is the real "out of thin air", using storage you already own.
6. **Speculative parallel development** (Astra): fork one environment into N, give each to an
   agent trying a different implementation, run the same acceptance suite, keep the winner and
   destroy the rest. Compute leased per hypothesis.
7. **Zero-secret sandboxes** (Gemini, Kimi): no API keys, SSH keys or DB secrets ever enter a
   preview. All egress goes through cliproxy plus a credential-injecting proxy that mints
   per-branch scoped tokens and logs every call.

## Risks and how this plan handles them

| Risk | Mitigation |
|---|---|
| Single-node control plane: any Talos extension change is a full outage | Use a maintenance window with an etcd snapshot and VM vzdump first. `talosctl rollback` is the fallback. Phase 5.4 is the real fix. |
| Nested virt overhead/instability (KVM inside KVM) | Phase 1 smoke test, then a single canary (gamma). Talos documents nested KubeVirt; Kata/QEMU nested needs proving in our smoke test. Measure build times before and after. |
| Kata memory overhead (each VM pre-reserves its memory) | Set `RuntimeClass.overhead`. ResourceQuota per preview namespace. The node at 24% RAM leaves room for about 8–10 small previews. Cap concurrency at 2–3 to start (Astra: 2 × 4 vCPU/8 GiB). |
| ZFS at 88% while adding more PVCs | Phase 0 gate (<80%) and the Phase 4 devbox reclaim. |
| Backups failing | Phase 0 gate: nothing moves without a green backup and a restore drill. |
| Agents with cluster RBAC can create resources | Scoped service account: only `preview-*` namespaces, with quotas and TTL enforced by the reaper. |
| Losing something only devbox has | 2-week powered-off freeze before destroy, plus a vzdump of VM 102 archived to TrueNAS. |
| Pairing expiry silently kills the fleet again | Longer TTL plus a reminder, and a Grafana alert when a fleet server has had no client sessions for 48h. |

## Open questions for you (tomorrow)
1. Is my reading in "What I read your message as" right? In particular: previews only, or should
   agents *themselves* become ephemeral (Phase 5.2)?
2. Is `/home/andrei` on devbox precious, or mostly disposable?
3. GPU worker: rebuild it, or drop it?
4. Do you want Phase 5.4 (bare-metal Talos, no Proxmox), or is that a step too far?
5. The three council disagreements: previews on Kata or KubeVirt, whether gamma gets a canary, and where the freed RAM goes. See [Council](#council).

## Council

Each member got the same self-contained, read-only brief: the facts above, your idea, and six
open questions. They were asked for their *own* architecture, not a review of this draft. None
of them ran anything against the infrastructure. Full answers are in the T3 child threads.

| Member | Verdict | Fleet (a) | Previews (b) | Devbox CPU/RAM goes to |
|---|---|---|---|---|
| GPT 6.3 Astra | GO-WITH-CHANGES | **Keep pods.** Agents exec into disposable VMs remotely. | **KubeVirt** (real machine: systemd, Compose) | Tainted preview worker on DL360 |
| Kimi K3.1 Pro | GO-WITH-CHANGES | Pods by default, Kata as an opt-in "isolated" class | Pods by default, KubeVirt only when a VM is truly needed | Leave unallocated (headroom) |
| Claude Fable 5.1 | GO-WITH-CHANGES | Kata via RuntimeClass, gamma canary, measure a week | **Kata** first; KubeVirt only if you need pause/resume | Talos worker on DL380 |
| Gemini 4 Neon | GO-WITH-CHANGES | Keep pods (drop sudo); Kata maybe later | `kubernetes-sigs/agent-sandbox` + Kata for app; **native pods** for PG/MinIO | Worker on DL380, toward multi-node |

**All four agree:**
- Don't fork Docker. Astra cites the `docker/sbx-releases` licence as *all rights reserved*. That
  isn't verified by me; check the repo before quoting it.
- The fleet isn't dead, so re-pair it first. (They were told this in the brief, so it's not
  independent confirmation.)
- Fix backups with a real restore drill and cut ZFS usage **before** any of this.
- Don't inflate the single Talos VM. The disk is the prize.
- Previews should be a declarative CRD (`PreviewEnvironment` or `SandboxClaim`) with quotas, TTL
  reaping and default-deny networking.

**Mostly agree:**
- Agents go through a scoped broker or CLI. Fable is fine with agents running `kubectl` on a
  scoped account.
- Seed preview data from dumps for now. Gemini would go straight to TrueNAS ZFS clones via
  `democratic-csi`.

**Where they disagree (your call):**
1. **Previews: microVM pods or real VMs?**
   - Astra wants KubeVirt, because agents want a whole Linux box.
   - Fable and I want Kata pods, because they're lighter and fit GitOps.
   - Gemini says a VM inside Talos inside Proxmox running Docker running Postgres is a
     "quadruple-layer abstraction". It would put only the untrusted app in Kata and run the
     databases as normal pods.
   - Kimi wants plain pods unless proven otherwise.
   - *My recommendation after the council:* start with **Kata app + native-pod PG/MinIO**
     (Gemini's split). It's the cheapest. Add KubeVirt as a lane only for previews that truly
     need systemd or pause/resume.
2. **Fleet: does anything move into a VM?** Astra and Gemini say no. Kimi says only as an opt-in
   class. Fable says canary gamma. The plan now says optional gamma canary.
3. **Where the freed RAM goes.** The options are a DL360 preview worker (isolates churn, same
   failure domain), a DL380 worker (second failure domain, but tight RAM next to TrueNAS), or
   nothing yet.

**New facts the council surfaced (verify before relying on them):**
- The Talos Kata extension is QEMU-only.
- Kata reportedly needs Cilium `veth` rather than `netkit`.
- dockerd inside Kata needs a block-mode PVC, or it degrades to `vfs`.
- KubeVirt v1.10 targets k8s 1.37 (Astra).
- `kubernetes-sigs/agent-sandbox` offers `SandboxTemplate`, `SandboxClaim` and warm pools
  (Gemini). It may save writing the controller.

**Strongest objection, all four in different words:** this is a nested-virtualisation platform
rewrite in response to an expired pairing token, on one host, with one control plane, failing
backups and a nearly full pool. The plan answers it with Phase 0 gates and by keeping the fleet
as pods. Thin Air has to earn its place on isolation and previews alone.

## Overnight v2: what changed after the research

Three read-only research passes ran overnight:
1. **Live inspection** of the cluster and devbox.
2. **Workflow mining** of your T3 history (`statev2.sqlite`, read-only) and your Claude transcripts.
3. **Web sweep** of how others run agent fleets.

The poster version is the "Operation Thin Air" artifact. These are the engineering deltas.

### Corrections to the earlier sections
- **Why the fleet "broke":** ~~30-day session TTL~~. **Superseded by the Act 0 findings (16 Dec) below.** The overnight TTL theory was wrong.
- **Backups are mostly fine.** 29 of 31 ReplicationSources succeeded last night, including everything in `code`. The two real problems:
  - `media/calibre-web` has never completed (`/data/.key: permission denied`).
  - `monitoring/homeassistant-alerts` is `paused: true`. That was set by hand, isn't in git, and the last sync was 28 Oct.
- **Node disk:** 353 of 398 GiB used (89%). hostpath ignores PVC sizes, and alpha's 20Gi `/home/t3` holds **133 GB** (beta 52 GB). The Phase 0 disk gate covers this node disk *and* the ZFS pool.
- **Security, new Phase 0 item:** the `fleet-kubectl` ServiceAccount is **cluster-admin**, and its token sits in each worker's kubeconfig. Scope it down before agents get more autonomy.
- **Image:** the workers run `ghcr.io/andrei-iacobb/patched/t3code-docker:0.28.10-p20261128` with an unused webtop desktop sidecar (0 requests in 72h). `sudo` isn't actually installed, despite `T3_ALLOW_SUDO=1`.
- **This checkout is 1,907 commits behind origin.** Pull or rebase before acting on anything here, and move this file onto a fresh branch.
- **Devbox disk:** 94 GB of the 398 GB is `~/.local/state/t3-dev-harness` and 86 GB is `~/work`. Docker could reclaim about 61 GB (images, build cache, volumes). There are about 15 exited containers from Nov 10–15.

### Workflow facts the design now follows
- About 1,600 of 1,775 T3 threads since October were created by agents. The fleet serves an orchestrator, not a typist.
- Fan-out, multi-model review rounds, councils and "work overnight" runs are the norm.
- Pain points:
  - Lost context ("resume", about 38 times).
  - Quota and rate-limit deaths (4 of 6 failed delegate callbacks).
  - Provider re-logins and pasted OAuth codes.
  - VPN flipping.
  - Disk: Mac data volume at 99%, worktrees 41 GB.
- **Mac load tonight:** load average 13/15/24 on an M4 Max, mostly three headless Android emulators (one at 340–640% CPU), plus 17 agent-CLI processes, Postgres and Ollama.
- **Must stay on the Mac:** iOS Simulator/Xcode, MFA browser sessions, work-site access through the Meraki fence, USB devices.

### Revised act order (replaces Phases 0–5)

| Act | What | Key change vs v1 |
|---|---|---|
| 0 Wake up | Re-pair, 90d bot tokens, 401/idle alert, homeops on a fresh worktree | New. Root cause corrected 16 Dec: client refresh desync, not TTL. |
| 1 Floor | Node disk + ZFS < 80%, calibre-web + HA-alerts backups, etcd snapshot, **de-admin fleet-kubectl** | Backups claim corrected. Security item added. |
| 2 Kata | `kata` (CH) + `kata-qemu` RuntimeClasses | Cilium `socketLB.hostNamespaceOnly=true`, plus a Kata MTU init container (`ip route replace … mtu 1450`), plus NFS `nolock` on Talos. |
| 3 Vault | cliproxy becomes a **secret-injecting egress gateway** (sandboxes get placeholder tokens) **and a quota-aware router** (fail over on 429/5h limits, queue, auto-resume at reset). Cilium egress: sandboxes reach only the proxy and registries. | New. Targets the #1 overnight failure mode. |
| 4 Thin Air | **kubernetes-sigs/agent-sandbox** v1.0.x (`SandboxTemplate`, `SandboxWarmPool` 1–2, `SandboxClaim`) instead of a home-grown controller. Per-claim worktree + auto-allocated PG/MinIO. URLs via the existing devports wildcard route. Archive on thread settle. | Replaces the v0 chart and v1 CRD. Memory snapshots aren't available on self-hosted Kata. Suspend means PVC kept, pod deleted. |
| 5 Emulator farm | Android emulators as KVM pods, streamed with scrcpy | New. The biggest single cut in Mac load. |
| 6 Ghost devbox | Devbox deleted. `ssh devbox` summons a template VM. Worktrees server-side, Mac keeps a thin view. | Was Phase 4. |
| 7 Tournament | Best-of-N with **N ≤ 3** and different models. CI is the judge. | Research: wasted work climbs quickly with N (one project measured about 9% at N=2 and about 42% at N=16). |
| 8 Never sleeps | Overnight queue aware of quota resets and Solis cheap windows. Phone push only for decisions. Morning digest. | New. |
| 9 Sky is the server | Bare-metal Talos, iLO power-on of the DL380 on demand, third control-plane node | Was 5.4. |

### Worth watching, not adopting yet
- **Kelos.** A k8s controller for agent Tasks/TaskSpawner/WorkerPool across Claude, Codex, Gemini and OpenCode. Its TaskSpawner (GitHub/cron/webhook) is a ready-made Act 8 queue.
- **NVIDIA OpenShell.** A policy-gated egress gateway (0.1.x).
- **E2B "Embed".** Firecracker snapshot plus auto-pause on one KVM host.
- **KubeVirt as an agent-sandbox backend.** Wanted, but not shipped.

### Licence facts (from the research)
- **Docker Sandboxes runtime:** proprietary. The `docker/sbx-releases` README says "Proprietary — Docker Inc.".
- **Sandbox Kit spec:** Apache-2.0 (v3).
- **Daytona:** went closed-source on 2026-06-11.

## Act 0 findings (16 Dec, live): the real reason the fleet "broke"

- **The sessions never expired.** On alpha, beta and gamma, the desktop's DPoP sessions are valid until **2027-01-06 19:30–19:31**. That is 7 Dec 19:31 plus 30 days: the TTL *slides* on refresh. The overnight "hardcoded 30 days, no renewal" claim was wrong.
- **The server is fine.** A freshly issued bearer token gets `200` from `/api/auth/websocket-ticket/rpc` and `/api/auth/session` (probe tokens were revoked straight after).
- **The client broke.** Since 7 Dec, the desktop (0.1.11-nightly.20261119) has got **401 on `POST /oauth/token`** (its refresh) from every environment. The Mac's `~/.t3/userdata/connection-catalog.json` was last written on **7 Dec at 19:31:20**, the same second the servers rotated the sessions. Most likely the client lost the rotated refresh tokens and has replayed stale ones ever since. devbox has no desktop session left at all. `delta.iacob.uk` doesn't respond (stale environment?).
- **Evidence kept** in `~/x/claude/backups/t3-act0-20261216/` (0600): the encrypted catalog plus the token-free session lists.
- **Fix:** re-pair from the Mac. Revoke the stale desktop sessions only *after* the new pairing works. Update the desktop nightly; it is 3 builds behind the servers' CLI (0.1.14).
- **`--ttl` works:** `t3 auth session issue --ttl 90d` gave `expiresAt` +90d. Use it for bot clients with minimal scopes. The `t3-dev-harness` bot sessions expire on **26 Dec**, and beta's mcp-client session on **24 Dec**.
- **Alert:** "only 401s from a client for more than 1h" on the fleet routes would have caught this on 7 Dec instead of 15 Dec.

## Progress log (16 Dec, executed)

| Act | Status | What happened |
|---|---|---|
| 0 Wake up | ✅ | Fleet re-paired; old sessions revoked; `CodeFleetClientLockedOut` alert (#1519). No bot tokens: t3-dev-harness script is gone. |
| 1 Floor | ✅ | Backups 31/31 (#1521: privileged movers), restore drill OK, etcd snapshot, ZFS zvols thin (`refreservation=none`, real use 51%). fleet-kubectl de-admined (#1521), then scoped (#1538-#1540): exec/restarts/Jobs/VolSync only in the six Pod Security baseline namespaces, and Flux patches limited to annotations + `spec.suspend` (VAP `fleet-flux-annotate-only`). Node disk 87% -> 73% (17 Dec): six Released openebs PVs deleted with the user's OK (syncthing, jellyfin-config, code-server, informate, old openwebui, minecraft-crossplay). Grow the VM 106 disk later. VM 109 kept. |
| 2 Kata | ✅ | Schematic 2ed2e479 (qemu-guest-agent + kata-containers 4.3.1) on v1.14.8, VM 106 snapshot `pre-kata-20261216` (#1524). RuntimeClasses `kata`, `kata-qemu`. No MTU or socketLB change needed (already set; 1500 works). gamma on Kata canary (#1525): limit 24→10 GiB. Cost vs beta: git status ~0.3 s vs 0.01 s, fsync-heavy sqlite ~8x slower (virtiofs). Soak review scheduled 23 Dec. |
| 3 Vault | ◐ | cliproxy does fill-first + quota project switching. **Model gateway (#1561):** sandboxes call `model-gateway.thinair-gw` with placeholder keys; nginx swaps in a sandbox-tier cliproxy key (SOPS), so no key enters a sandbox. Sandboxes can no longer reach cliproxy directly; tested: placeholder→200, real chat OK, direct cliproxy blocked, revoking the key→401. One sandbox-tier key, not per-sandbox. **Fleet egress:** Hubble on (17 Dec, #1578/#1579), exporting new outbound flows from `code` to `/var/run/cilium/hubble/fleet-flows.log` on the node. Build the allowlist from a few days of flows; not enforced. Gotcha: Hubble export `allowList` entries must be JSON strings; a YAML map crash-looped Cilium for ~2 min. |
| 4 Thin Air | ✅ | agent-sandbox v1.0.14, `dev` Kata template + warm pool of 1, Cilium fence, fleet RBAC, `scripts/thinair` CLI on all workers + agent docs (#1526). Claim in 2 s. |
| 5 Emulators | ✖ removed | Plan was fleet-usable emulators inside Kata. Go/no-go failed: the kata-containers 4.3.1 guest kernel has no KVM (vmx is exposed under `kata-qemu`, `/dev/kvm` gives No such device). A privileged runc emulator is not a boundary, so `thinair-android` was removed (#1541) and the android-device-sandbox hold stands. Revisit with a KVM-enabled guest kernel or a dedicated emulator host. |
| 6 Ghost devbox | ✅ | devbox (VM 102) archived 17 Dec (`vzdump-qemu-102-2026_12_17-21_11_45.vma.zst`, 164 GB, zstd-verified; config in `vm-archive/configs/102-devbox-20261217.conf`) and destroyed; devbox/devbox-apps routes removed (#1581). Tailscale subnet router in-cluster (#1531/#1532). NAS room came from deleting the NinjaOne and laptop-clone dumps and ~70 GB of leftover ClickHouse system-log tables. |
| 7 Tournament | ✅ | `tournament` skill on the fleet (N≤3, CI judge, thinair sandboxes). |
| 8 Never sleeps | ◐ | 07:45 digest (now also NAS pools, model gateway, auto-resume log). Alerts: ThinAirWarmPoolEmpty (#1543), VolSyncBackupStale/VolSyncMoverFailing/ForgejoBackupStale/TrueNASPoolFillingUp/TrueNASPoolCritical (#1555). **Quota auto-resume:** T3 scheduled task every 30 min: finds threads whose last run failed on a provider limit message in the last 24h, waits for the reset, sends one 'carry on' (max 3 per run), state in `~/x/claude/quota-resume/state.json`. Dry run matched the 5 historical stops and correctly skipped them; the live send path is unproven until a real stop happens. alpha/beta/gamma re-linked 17 Dec; alpha also links beta and gamma (hub for phone access via T3 Connect, sign-in pending). Daily 07:30 'Fleet link keeper' keeps links from expiring. |
| 9 | — | Separate project. |

Known gap: `fleet-operator` grants pods/exec cluster-wide, which includes privileged system pods (e.g. Cilium) - effectively node root. Narrow it to app namespaces when convenient.

### 17 Dec follow-ups
- **NAS full:** TrueNAS `sexy-pool` was already below 10% free on 15 Dec: `TrueNASPoolAlmostFull` fired and Hermes paged Discord on 15, 16 and 17 Dec, but nobody acted. Overnight 16-17 Dec it hit 96% and the beta, atm10, minecraft-bedrock and Forgejo backups failed. With the user's OK, deleted the orphaned MinIO prefixes `volsync/{ollama,informate,jellyfin}` (67 GB), so the pool is at 87%; failed backups were re-run and pass. #1555 adds backup-age and pool-trend alerts (same Hermes -> Discord route). Not approved yet: older vm-archive dumps (~72 GB) and other orphaned volsync prefixes.
- **Fleet guard (#1553):** `cluster-secrets` (including a Proxmox root@pam token) is in every namespace, and `ai-sandboxes/terminals-operator` has cluster-wide pod and secret access. VAP `fleet-workload-guard`: the fleet may only scale or restart workloads, and its Jobs must use the default SA and mount no Secrets. Fleet binding dropped from ai-sandboxes. `default` stays closed to the fleet until forgejo-runner (privileged) moves out of it.
- **forgejo-runner (#1556):** moved to namespace `forgejo-runner` (privileged, ingress denied because dind listens on tcp/2375 without TLS, no cluster-secrets). Runner identity kept via the SOPS secret. `default` now enforces baseline and the fleet is bound there (#1557 forgejo seccomp RuntimeDefault, #1560).
- **Fleet Forgejo identity (17 Dec):** the fleet used to push as the owner account (admin, no branch protection), so RBAC/VAP only stopped accidents. Now the workers use `fleet-bot` (not admin; write on homeops, neatplan, planum, visitor-management-app-cc; token scopes repository/issue write + user read). homeops `main` is protected: only `andrei` may push or merge, no status checks required (CI is red). Tested from alpha: push to main refused, branch push and PR open OK, bot merge refused (405). Old worker credential kept as `forgejo-credentials.pre-fleet-bot` on each worker; revoke the old token once confirmed unused. Fleet docs say PR-only.
- **CI:** `Flux Local Test` has failed since 16 Dec 21:45 because neatplan's OCIRepository references `git-iacob-pull-secret`, which exists in the cluster but not in git. Live cluster unaffected.
- **Model gateway notes:** the sandbox key exists only in cliproxy's PVC config (`/data/config.yaml` api-keys), not in git. A sandbox can use every cliproxy model (including `work/` routes); the gateway caps each sandbox at 30 req/min (burst 20) and 6 connections. Template changes don't roll the warm pool: delete the warm pod after changing `template.yaml`.
