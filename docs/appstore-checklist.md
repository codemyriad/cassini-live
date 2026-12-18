# App Store checklist

What publishing Zirmeto Live to the Nextcloud App Store needs, in order, and
where each item stands as of 2026-12-18. The release mechanics are in
[release.md](release.md). Tick items here as they land.

In short: the code is ready, the certificate is issued, the app is registered
and the setup in section 4 is done; nothing has been released.

Cassini (`gocassini`) went through the same steps: its first App Store release
was `0.2.0-alpha.3` (2026-07-11), after running `0.1.0` internally.

## 1. In this repository (scaffolded on `feat/appstore-release`)

- [x] Store manifest `appinfo/info.xml` under the app id `zirmeto_live`, with a
      store description, `<documentation>`, `<author>`, categories, bugs and
      repository links.
- [x] `scripts/check_manifest.py` validates the manifest against the vendored
      store schema and keeps its version equal to `pyproject.toml` and
      `__version__`.
- [x] Release scripts ported from gocassini: `lib-release-version.sh`,
      `release-version.sh`, `prepare-release.sh`, `release-preview.sh`,
      `fold-changelog.sh`, `extract-release-notes.sh`, `check-tag-branch.sh`,
      `sync-release-to-main.sh`. The version bump rewrites all four files that
      carry the version, `uv.lock` included.
- [x] Store package: `build-appstore-tarball.sh` (allowlist: manifest,
      `img/app.svg`, `CHANGELOG.md`, `LICENSE`; signing via `occ-nextcloud.sh`)
      and `validate-appstore-tarball.sh` (single `zirmeto_live/` root, id,
      version, image tag, size limits, store schema, no key material, refuses
      any app id but the store's).
- [x] `scripts/appstore-keys.sh`: the CSR and the registration signature, run
      by hand outside CI. It refuses to write a key inside the repo.
- [x] `.gitignore` refuses `*.key`, `*.crt`, `*.csr` and `build/`.
- [x] `CHANGELOG.md`, `changelog.d/` with its README, and the PR gate
      `.github/workflows/changelog-check.yml`.
- [x] `.github/workflows/image.yml`: a `v*` tag pushes `:<version>` (amd64 +
      arm64, each built and smoke-tested natively) after checking the tag equals the version and sits on its branch; a
      manual run pushes only `:sha-<commit>`.
- [x] `.github/workflows/release.yml`: validate, unsigned package, then one
      approval in the `Release` environment; waits for the image, signs,
      creates the GitHub release, posts to apps.nextcloud.com.
- [x] `check.yml` gains a `release-tooling` job: shellcheck, the scripts' tests,
      an unsigned package built and validated. `scripts/package.py` (the old
      source tarball) is retired.
- [x] `docs/release.md`.

Verified locally: `./scripts/test-release-tooling.sh` 168/168 (the store-schema
steps through lxml stand-ins for `xmllint`/`xsltproc`), shellcheck clean,
`check_manifest.py` passes; `check.yml`, with its `release-tooling` job, passes
in CI on this branch. **Not verified:** `image.yml` and `release.yml` have never
run (they need the branch on `main`, and `release.yml` the `Release`
environment); `occ-nextcloud.sh` signing ran only with a stand-in key, in the
local store rehearsal.

## 2. Decisions (settled 2026-11-11)

- [x] **The store app id: `zirmeto_live`** (renamed from `cassini_live` on
      2026-12-15, before any release). It can't be renamed after the
      certificate is issued. The older `live_transcription` drop-in manifest
      stayed for a short time, for installs made before the store release, and
      has been removed: `appinfo/info.xml` is now the store manifest.
- [x] **The first version: `0.12.0-alpha.1`, signed but not sent to the
      store; the first store version is `0.12.0`** (settled 2026-12-18). Not a
      restart at 0.1.0: the hosts still hold old `cassini-live:0.1.0` images
      that a `ghcr.io → local` mapping would pick up.
- [x] **Main's version.** Main is at 0.11.6 (0.11.0 is the deployed version), so the first
      cut is `prepare-release.sh --bump minor` → `0.12.0-alpha.1`. After the first
      beta, main carries the next untagged `X.Y.0-alpha.0`, as in Cassini.
- [x] **Release branches: Cassini's model.** Alphas on main; `release/X.Y`
      from the first beta, carrying the rest of the X.Y line; fixes land on main
      and are cherry-picked.
- [x] **arm64: native runners, as in Cassini.** `image.yml` builds and
      smoke-tests each platform on its own runner (`ubuntu-24.04`,
      `ubuntu-24.04-arm`), pushes by digest, and joins the digests into one
      tagged multi-arch image. Not yet run.

## 3. Code before the first store release

Everything here is done.

- [x] The app id comes from AppAPI: `zirmeto_live/appapi.py` reads `APP_ID`
      once (`create_app`, and the `capacity` CLI) and everything below gets it
      passed in.
- [x] Captions start from the panel: the USER routes `POST` and `DELETE
      /mock_talk_proxy/live-transcription/{token}` (`zirmeto_live/mock_talk_proxy.py`,
      checks in `zirmeto_live/call_access.py`) stand in for Talk's endpoints.
      They re-check, as the caller, room membership and the lobby, that the
      session is the caller's own (and in the call, to start), CSRF
      (`X-Zirmeto-Request`, same origin, JSON) and 10 toggles a minute per
      user, then send the native `/api/v1/call/transcribe` the request Talk
      sends, over HTTP. In the manifest and `check_manifest.py`. Guests can't
      use them: USER proxy routes need a Nextcloud login. `POST
      /captions/transcribe` is the earlier form, kept for one release.
- [x] The native caption API answers as `nextcloud/live_transcription` does
      (routes, status codes, `{"error": ...}`, messages), translation routes
      included: they say translation is not available. `auto` is the one
      added language. None of it is reachable from the browser.
- [x] `ui/src/captions.js` posts to the stand-in route instead of Talk's
      `/live-transcription/{token}`, with the tab's Talk
      session id (the signalling connection's `nextcloudSessionId`) as
      `ncSessionId`, `langId: auto` and the `X-Zirmeto-Request: 1` header. The
      UI fixture server accepts only that request.
- [x] Proxy paths from the app id, not the literal: the settings form's
      link (`settings_page.page_url(app_id)`), the auth middleware's
      `EX-APP-ID` check, and the panel bundles and bookmarklets, which the
      build leaves with a placeholder (`ui/src/app-id.js`) that
      `panel_page.create_router(app_id)` fills in. `replay.py` finds models
      under `APP_PERSISTENT_STORAGE` instead of a fixed volume path.
- [x] PR #8 (0.11.0, diagnostics page) is on main through #12, and its routes
      are in the manifest.
- [x] The HPB secret can be entered after installation, on the settings
      page's **Talk connection** section: Nextcloud 34 and later show no deploy
      options on the Apps page.
- [x] The entrypoint gives the persistent volume, which AppAPI creates owned
      by root, to the unprivileged account the app runs as.
- [x] The panel retries starting captions while the call is on and shows the
      server's reason until they start.
- [x] Screenshot: `img/screenshots/01-talk-transcript-panel.png` (a Talk call
      with the transcript panel; made on a local Nextcloud with made-up users
      and synthetic speech), listed in `appinfo/info.xml` by its
      raw.githubusercontent.com URL on `main`, as Cassini does. The file is on
      `main` (PR #15) and the URL resolves. Up to 10 are allowed; the Apps
      page shows only the first.
- [x] The store description in `appinfo/info.xml` describes store mode: the
      panel's bookmark starts captions, logged-in users only, and the container
      limits are set after installation.
- [x] `docs/install.md` (the store's admin documentation link) starts with the
      App Store install, and the README and the other docs name only
      `zirmeto_live`.

Stacked on this branch, not needed for the release:

- `feat/home-page`: a **Zirmeto Live** entry in Nextcloud's app menu, with the
  transcript bookmark and, for administrators, what is left to set up.
- `docs/appstore-install-verified`: the record of a full install from a local
  stand-in store on Nextcloud 35, in `docs/verification.md`.

## 4. Outside the repository (each needs a person)

- [x] Generate the key and CSR on a trusted machine:
      `./scripts/appstore-keys.sh csr ~/secure/zirmeto_live`.
- [x] Open a PR with `zirmeto_live.csr` to
      [nextcloud/app-certificate-requests](https://github.com/nextcloud/app-certificate-requests),
      once `main` carries the id: the reviewer compares the two. Keep the whole
      PR template, filled in; a person signs off the commit. The request under
      the old name,
      [#1437](https://github.com/nextcloud/app-certificate-requests/pull/1437),
      was closed for the rename. Done as
      [#1611](https://github.com/nextcloud/app-certificate-requests/pull/1611).
- [x] Receive the signed `zirmeto_live.crt` (a manual review): issued
      2026-12-17, with #1611's merge.
- [x] Register the app on apps.nextcloud.com (**Register app**) with the
      certificate and `./scripts/appstore-keys.sh register-signature <key>`.
      [apps.nextcloud.com/apps/zirmeto_live](https://apps.nextcloud.com/apps/zirmeto_live)
      exists, without a release.
- [x] App Store API token: the token belongs to the store account, not to an
      app, so the release account's existing token is used.
- [x] GitHub: the `Release` environment exists, set up as Cassini's: required
      reviewers, deployments from `main` and `v*` tags.
- [x] GitHub: `APPSTORE_TOKEN` is in that environment.
- [x] GitHub: replace `APP_PRIVATE_KEY` in that environment with the
      `zirmeto_live` key. Updated 2026-12-17; that the key and the certificate
      are a pair is first proven by a signed run of `release.yml`.
- [x] GitHub: add `APP_PUBLIC_CRT` to that environment. Added 2026-12-17.
- [x] GitHub: add the `skip-changelog` label.
- [x] GHCR: make `ghcr.io/codemyriad/zirmeto-live` public; AppAPI pulls
      without credentials. A manual run of `image.yml` on `main` (2026-12-18)
      created it with a `sha-` tag, the first passing amd64 and arm64 builds,
      and it pulls anonymously.
- [x] `codemyriad/zirmeto-nc-live` is public: the store links to it, and
      screenshot URLs must resolve.

## 5. First release

In this order:

- [x] Merge this branch to `main` (and, if they are to ship, the branches
      stacked on it).
- [x] Run `image.yml` by hand on `main`; make the GHCR package public.
- [ ] Cut the first pre-release on `main`:
      `./scripts/prepare-release.sh --bump minor --push` (0.11.6 →
      0.12.0-alpha.1). It folds the changelog fragments and pushes the tag,
      which starts `image.yml` and `release.yml`; `release.yml` then waits
      for approval in the `Release` environment.
- [ ] Reject that approval, and run `release.yml` by hand on the tag with
      `publish_appstore=false`: a signed package on a draft GitHub release,
      nothing in the store. Check the package's signature against the
      certificate Nextcloud issued (`occ integrity:check-app`).
- [ ] Cut the stable release on its own branch: `git switch -c release/0.12
      main`, then `./scripts/prepare-release.sh --version 0.12.0 --push`. The
      alpha consumed the fragments and `release.yml` refuses a version
      without a changelog section, so add a fragment first. Approve: this
      upload is the first proof of the store token.
- [ ] Bring the release back to main: `./scripts/sync-release-to-main.sh
      --version 0.12.0` on a branch from main.
- [ ] Install from the store on a clean Nextcloud 33, 34 and 35 with HaRP; run
      a captioned call through the transcript panel.
- [ ] Then switch staging, and later production, from their current
      hand-made installs to the store's `zirmeto_live`, following the Zirmeto
      Live runbook in `codemyriad/systems`
      (`systems/codemyriad/cassini-live/`). That runbook's scripts default to
      the old container name and need the new one first.
