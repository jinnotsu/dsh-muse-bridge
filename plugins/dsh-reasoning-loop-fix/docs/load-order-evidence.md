# Load-order evidence for @local/dsh-reasoning-loop-fix

Scope: how a `@local` bundle plugin is loaded relative to `@deepseek-ai/dsh-llm-pi-ai` in the
`dsh` web runtime, what a Cordis plugin can reach at startup, and which of the spec's mechanisms
((a) in-memory interception, (b) earliest on-disk check-and-patch, (c) on-disk patch + surfaced
"restart required") the platform actually supports.

Environment: `dsh` 0.2.2-rc.5, node v24.22.3, live web process pid 207823
(`node /home/jin/.local/share/dsh-node/bin/dsh web --no-open --trusted-host ...`, started
2026-12-04 17:35:25). All probes below ran in scratch directories under `/tmp`; the live package
was only read.

---

## 1. Load order: a @local bundle insert row vs. dsh-llm-pi-ai

**Finding: config order does not order module work. All rows' imports start concurrently, and
plugin `apply()` runs after that row's own import resolves — so no plugin row can get ahead of
`dsh-llm-pi-ai`'s import, whichever position it occupies in the tree.**

Mechanism, in code:

- `/home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/src/profile-boot.ts:336`
  calls `boot(NAME, rootConfig, readProfilePatches(...), prepare)`.
- `/home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-app-boot/src/index.ts:1220`
  `export async function boot(...)`; `:1244` `await ctx.plugin(Loader)`; `:1253`
  `await ctx.get('loader')?.await()` — one `root Include` entry applies the whole tree.
- `/home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/cordis-plugin-loader/src/config/group.ts:49-66`
  `async update(config)` → `await Promise.all(ids.map(async (id) => { if (newMap[id]) await this.create(newMap[id]) ... }))`
  — **every sibling entry is created concurrently; there is no serial order**.
- `.../cordis-plugin-loader/src/config/entry.ts:225-237` `_init()`:
  `moduleNamespace = await this.parent.tree.import(this.options.name, this.getOuterStack)` …
  then `this.fiber = this.ctx.registry.plugin(plugin, this.options.config, ...)` and
  `this.loader.showLog(this, 'apply')`. Import (incl. top-level await) completes before `apply()`.
- `.../cordis-plugin-loader/src/config/tree.ts:182-198` `import(name, ...)` →
  `await this.ctx.loader.internal.import(name, this.ctx.baseUrl!, {})` — a native ESM import
  through Node's internal loader, therefore subject to the ESM module cache.

Command evidence (scratch profile, `@local/late-probe` listed **after** `@deepseek-ai/dsh-base`,
i.e. last):

```
[run] startedBundles: ["@deepseek-ai/dsh-base","@local/late-probe"] | skipped: []
[late] {"at":"apply","t":1796378090520,"internal":"v2","cacheSize":2516,
        "piJobPresent":true,"piModuleWrap":true,"phase":2,"linked":"object",
        "providers":["deepseek-official","deepseek-account","opencode"],"namespaceOk":"function"}
```

Five consecutive runs reproduce it (`piJobPresent:true`, `phase:2`, `namespaceOk:"function"`).
`phase 2` = the job is already evaluated, so pi-ai's module has run before the last row's apply.

The earliest-possible row does not help either — a plugin row placed **first** in a raw config
before `@deepseek-ai/dsh-llm` and `llm-pi-ai`:

```
- id: early
  name: './early.mjs'
- id: llm
  name: '@deepseek-ai/dsh-llm'
- id: llm-pi-ai
  name: '@deepseek-ai/dsh-llm-pi-ai'
```
```
[early] module top-level t= 1796378135114
[early] apply t= 1796378135119 | pi-ai job present = true | moduleWrap = true
```

and in a bundle-shaped scratch profile (`early-probe` listed after base):

```
[early] module top-level t = 1796378125433
[early] apply t = 1796378125543 {"urls":["file:///.../@deepseek-ai/dsh-llm-pi-ai/lib/index.js"],
  "jobs":[{... "hasModule":true,"phase":2}],"cacheSize":2516}
```

So even the first-created entry sees pi-ai's job already registered/evaluated: the sibling imports
are dispatched in the same microtask batch, and pi-ai's module-level code is tiny.

Activation is service-driven, not order-driven: `@deepseek-ai/dsh-llm-pi-ai/src/index.ts:99`
`export const inject = ['llm']`; its `apply` builds the adapter at `src/index.ts:240`
(`const adapter = new PiAiAdapter({` …) and registers it at `src/index.ts:334`
(`registration = ctx.llm.registerAdapter(routes, adapter)`). A probe with `inject: ['llm']`
observed `providers: []` at its own apply time and the full list after boot.

Consequence for the plugin: **do not design around being first.** The row order is irrelevant;
reachability must be established from the running process instead.

## 2. What a Cordis plugin can reach at startup

Reachable, verified:

- **Filesystem** — ordinary `node:fs`. Nothing gates it.
- **Lifecycle hooks** — `inject: ['llm' | 'loader' | 'pluginPackages' | ...]`;
  `ctx.on('llm/stream', listener)` (public waterfall, declared
  `@deepseek-ai/dsh-llm/src/index.ts:56-78` with `@mode waterfall`, invoked from
  `:1187-1196` `this.ctx.waterfall(this, 'llm/stream', options, () => this.adapterStream(...))`);
  `ctx.get('appReady').onReady(cb)` (provided by `@deepseek-ai/dsh-cmdline/src/index.ts:88`,
  committed only after boot — `src/profile-boot.ts:354-357`).
- **The pi-ai module namespace itself** — `await import('@deepseek-ai/dsh-llm-pi-ai')` works inside
  `apply()` provided the plugin declares it in `peerDependencies`
  (`"@deepseek-ai/dsh-llm-pi-ai": "0.2.2-rc.5"`), because dsh-app-boot's resolution router maps a
  linked root's bare specifiers to the installation copy. Probe:

  ```
  {"dynamicImportMs":10,
   "resolvedUrl":"file:///home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-llm-pi-ai/lib/index.js",
   "sameNamespaceObject":true,"hasDetect":"function","code":"REASONING_LOOP",
   "hasPiAiAdapter":"function","adaptersRegisteredAtApply":["opencode"]}
  ```

  Without the peer dependency the import fails loudly:
  `late-probe (@local/late-probe): failed to import: Error [ERR_MODULE_NOT_FOUND]: Cannot find package '@deepseek-ai/dsh-llm-pi-ai' imported from /tmp/late-probe-plugin/index.js`.

- **The live adapter class, patchable in memory** — `PiAiAdapter.prototype` is mutable:
  `Object.getOwnPropertyDescriptor(PiAiAdapter.prototype, 'stream')` →
  `{"writable":true,"enumerable":false,"configurable":true}`, own methods
  `constructor, imageRequestTarget, current, profileOf, modelOf, providerInfo, providerRetryPolicy,
  listModels, resolveModel, modelInfo, prepareCall, stream, streamWithSnapshot`.
  Patching `streamWithSnapshot` in a plugin mounted **after** boot hit the already-registered
  instance (clean re-run of `/tmp/order-proof4/run.mjs`):

  ```
  [run] boot settled; entries = 100 | hot-bundle present = false
  [run] PiAiAdapter registered before hot mount = true | proto untouched = true
  [hot] mounted AFTER boot; patched PiAiAdapter.prototype.streamWithSnapshot | pi module URL = file:///...dsh-llm-pi-ai/lib/index.js
  [run] hot-bundle mounted after 500 ms without restart
  [run] same adapter instance = true | proto patched in place = true
  [run] stream threw: MISSING_CREDENTIAL
  [run] intercepted calls from the live registered adapter = 1
  ```

  Note the mounting itself: a newly registered `@local` bundle is mounted **live, no restart**,
  because `@deepseek-ai/dsh-hmr` watches `profile/package.json` (see §4).

- **The LLM service internally** — `LlmRuntime` keeps `private adapters = new Map<string,
  AdapterRegistration>()` (`@deepseek-ai/dsh-llm/src/index.ts:370`), readable via
  `Reflect.get(ctx.llm, 'adapters')`. Public API is `registerAdapter(providers, adapter)` (`:416`,
  `DUPLICATE_ADAPTER` at `:458`, all-or-nothing, handle has `.replace`) and
  `listProviders()`; there is no public `getAdapter`.

- **Node's internal ESM load cache** — `ctx.loader.internal` (module-loader bridge at
  `.../cordis-plugin-loader/src/internal.ts:131` `fromInternal()`, version detection at `:138`
  `typeof raw.getOrCreateModuleJob === 'function' ? 'v2' : 'v1'`; it needs no
  `--expose-internals` because it falls back to the `node-addon-require-builtin` addon, see
  `@deepseek-ai/dsh-hmr/src/package-manifest.ts:69-90`). Shape:
  `loadCache: Map<string url, {javascript: ModuleJob}>`, `ModuleJob = { url, loader,
  module?: ModuleWrap{getNamespace()}, linked, phase, ... }`. Probed live: `internal: "v2"`,
  `cacheSize: 2516`, pi-ai's URL present with `moduleWrap: true`, `phase: 2`.
  Namespace objects are sealed — `Object.isExtensible(ns) === false`, assignment throws
  `TypeError: Cannot assign to read only property 'marker' of object '[object Module]'` — so only
  objects the namespace points to (the class/prototype, singletons) can be patched.

## 3. Does on-disk patching during startup affect the current process?

**No for already-imported modules; yes only for modules first imported after the write, and only
for a later process in practice.**

Proof A — same process, disk changed, module already imported (`/tmp/reimport-probe/run3.mjs`):

```
[plug] apply marker ORIGINAL pid 226270
[run3] 1) same process, before patching disk: ORIGINAL
[plug] apply marker ORIGINAL pid 226270
[run3] 2) same process, after patching disk + re-boot: ORIGINAL
[plug] apply marker PATCHED pid 226270
[run3] 3) same process, after loadCache eviction + re-boot: PATCHED
```

Only an explicit eviction of the URL from `loadCache` (`Map.prototype.delete.call(...)`, what
`@deepseek-ai/dsh-hmr` does at `src/index.ts:763-779`) re-imports the edited file.

Proof B — racing a sibling on disk is lost (`/tmp/order-proof3`): plugin writes the sibling's file
at module top level, before its own `apply`:

```
[early2] module top-level t = 1796378152631 | wrote on-disk patch = true
[twin] apply VERSION = ORIGINAL
[early2] apply t = 1796378152633 | twin job already in cache = true | twin module wrap = true
[run] twin namespace VERSION = ORIGINAL | file on disk now = PATCHED
```

The sibling was already linked/instantiated; the on-disk edit lands after the fact.

Proof C — a module imported *later* in the same process does pick up the change
(`/tmp/race-probe/run5.mjs`): `[patcher2] patched late.mjs …` → `[late] apply VERSION = PATCHED`.
That is not the situation for `dsh-llm-pi-ai`, which is imported during the same boot batch.

Live-package corroboration: the installed package files carry mtime `2026-12-04 17:21:55`, the web
process started `17:35:25` — the running process loaded the already-patched module, so the fix is
active in memory today. Any edit made *now* would only be picked up by a future process.

## 4. Chosen mechanism

**Primary (b): on-disk check-and-patch at plugin startup, effective for the next session/process.
Same-process safety net (a): patch `PiAiAdapter.prototype` in memory from the plugin module, which
is reachable and safe (§2). Residual case (c): when the on-disk state is newer than what the current
process loaded, the status file must say `restartRequired: true`.**

Justification, in the spec's own preference order:

- (a) alone is not sufficient: the in-memory seams (`PiAiAdapter.prototype`, `llm/stream` waterfall)
  can only wrap the already-loaded code; they cannot install the `allowEmptySignature` /
  `REASONING_LOOP` logic into the adapter's captured references, and they vanish on restart.
  A pure-prototype wrapper is also the wrong tool for the durable guarantee the task asks for.
- (b) is the durable mechanism and is *always* runnable from a Cordis plugin (plain `node:fs`,
  and the exact package dir is available before touching anything, see §5). Its limit is
  process-local: it takes effect on the next boot.
- (c) is required only to be honest about that limit. The plugin can decide it *without guessing*:
  it can `await import('@deepseek-ai/dsh-llm-pi-ai')` and `loader.internal.loadCache.get(url)` to
  see both the on-disk markers and the module the process actually holds (§2, §3).
- Registration itself needs no restart: `@deepseek-ai/dsh-hmr` is mounted in the web profile
  (`/tmp/web-tree.yml:10-14`, `- id: hmr / name: '@deepseek-ai/dsh-hmr' / disabled: !!js
  '!ctx.get(''profileContext'')' / config: root: []`) and watches `profile/package.json`
  (`@deepseek-ai/dsh-hmr/src/index.ts` `[Service.init]` :355-370 requires `profileContext` +
  `appReady`, otherwise `Profile HMR requires application readiness`). Probed live mount:
  `[run] hot-bundle mounted after 500 ms without restart`. What HMR does **not** do in this
  profile is replace changed module source: editing a plugin file left
  `[hmr-module] live module NOT replaced within 6s; MARK still = V1 | disk MARK = V2`.

Recommended behaviour therefore: on activation → resolve the package dir from the resolution table
→ read markers → if absent, apply the saved patch atomically → re-verify markers and run the saved
tests → write status `applied` / `already-present` / `failed` with `restartRequired` and timestamp →
optionally add the in-memory prototype guard so the current process is protected until the next
restart.

## 5. Exact install paths and which artifacts carry the markers

- Package path (the only copy on disk; the web profile's `node_modules` does **not** contain it):
  `/home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-llm-pi-ai`
  version `0.2.2-rc.5`, `"type": "module"`, `main: lib/index.js`.
- The web profile resolves it through the global installation:
  `import.meta.resolve('@deepseek-ai/dsh-llm-pi-ai')` from the dsh install →
  `file:///home/jin/.local/share/dsh-node/lib/node_modules/@deepseek-ai/dsh/node_modules/@deepseek-ai/dsh-llm-pi-ai/lib/index.js`.
  Runtime resolution entry: `{name:"@deepseek-ai/dsh-llm-pi-ai", packageDir:"<path above>",
  version:"0.2.2-rc.5", declarer:".../@deepseek-ai/dsh-base/package.json", scope:"installation"}`,
  also exposed at runtime via `ctx.get('pluginPackages').resolution.entries`.
  (`packageOf(name, baseUrl)` resolves relative to the caller and is therefore unreliable from a
  linked plugin — use the resolution table.)
- Markers and their locations (all present today ⇒ the plugin must no-op):

| Artifact | Marker | Line |
| --- | --- | --- |
| `lib/index.js` | `allowEmptySignature: "offer",` | 469 |
| `lib/index.js` | `allowEmptySignature: z.boolean(),` | 1029 |
| `lib/index.js` | `const REASONING_LOOP_CODE = "REASONING_LOOP";` | 1567 |
| `lib/index.js` | `REASONING_LOOP_MIN_REPEATED_CHARS = 600` | 1568 |
| `lib/index.js` | `function bindThinkingToPrefix(context, api, prefixDigests, manualThinking, allowEmptySignature, onOmitted)` | 1796 |
| `lib/index.js` | `const dropUnsigned = !allowEmptySignature;` | 1798 |
| `lib/index.js` | `const allowEmptySignature = model.api === "anthropic-messages" && model.compat?.allowEmptySignature === true;` | 2181 |
| `src/prefix-binding.ts` | `allowEmptySignature: boolean,` / `const dropUnsigned = !allowEmptySignature` | 111 / 115 |
| `src/adapter.ts` | `const allowEmptySignature = model.api === 'anthropic-messages'` | 474-475 |
| `src/reasoning-loop.ts` | `export const REASONING_LOOP_CODE = 'REASONING_LOOP'` / `MIN_REPEATED_CHARS = 600` | 14 / 17 |
| `src/stream.ts` | `import { detectReasoningLoop, reasoningWindow, REASONING_LOOP_CODE }` / use | 17 / 201 |
| `src/index.ts` | `export { detectReasoningLoop, REASONING_LOOP_CODE }` | 95 |
| `lib/types/catalog.d.ts` | `allowEmptySignature` | 127, 237 |
| `lib/types/index.d.ts` | `export { detectReasoningLoop, REASONING_LOOP_CODE }` | 11 |
| `lib/types/prefix-binding.d.ts` | 6-arg `bindThinkingToPrefix(... allowEmptySignature: boolean ...)` | 50 |
| `lib/types/reasoning-loop.d.ts` | `detectReasoningLoop` declaration | 42 |

- Negative control: `grep -c 'REASONING_LOOP_CODE = "REASONING_LOOP"' src/stream.ts` → `0`, so an
  absent marker is distinguishable from a present one when classifying a future upstream version.
- Files touched by the fix carry a newer mtime than the rest of the package
  (`src/{adapter,index,prefix-binding,reasoning-loop,stream}.ts` + `lib/index.js` all
  `2026-12-04 17:21`, dir mtime `2026-11-30 20:21`) — a useful secondary signal, not the primary one.

## 6. Probe inventory (reproducible)

| Probe | Question | Result |
| --- | --- | --- |
| `/tmp/order-proof` | last bundle row sees pi-ai | `piJobPresent:true, phase:2` (5/5 runs) |
| `/tmp/order-proof2` | first row sees pi-ai | `hasModule:true, phase:2` |
| `/tmp/toplevel-probe` | raw config, early row | `[early] apply … pi-ai job present = true` |
| `/tmp/order-proof3` | patch a sibling on disk from module top level | sibling still `ORIGINAL` |
| `/tmp/reimport-probe` | disk edit vs ESM cache | `ORIGINAL` → eviction → `PATCHED` |
| `/tmp/esm-cache-probe` | mutate a namespace export | `TypeError: Cannot assign to read only property` |
| `/tmp/pi-probe` (probe18) | in-apply marker verification | `sameNamespaceObject:true, code:"REASONING_LOOP"` |
| `/tmp/order-proof4` | live HMR mount + prototype patch | mounted in 500 ms, `intercepted calls = 1` |
| `/tmp/pi-probe` (hmr-module) | does HMR replace changed module source | no (`MARK still = V1 | disk MARK = V2`) |

All probes boot via `dsh-app-boot`'s `boot()` with scratch `$DSH_HOME`s and disposal via
`ctx.fiber.dispose()`; the live installation was never written to.
