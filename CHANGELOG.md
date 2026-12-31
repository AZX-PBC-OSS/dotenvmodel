# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.13.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.12.0...v1.13.0) (2026-12-31)


### Features

* **introspection:** isolate get_fields() and iter_fields() snapshots ([#245](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/245)) ([9637983](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/9637983d2ea653f3d8d9e451e1ef601592f74c73))


### Bug Fixes

* **defaults:** reject empty string defaults that coerce to None on non-Optional fields ([#242](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/242)) ([28eabc2](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/28eabc2e2016ca93569529386b9a1e6c57d927c3))
* **describe:** validate output format and config classes before rendering ([#247](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/247)) ([d26f4f4](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/d26f4f44f2826c85bd33d778c209dea67456f6be))
* **fields:** validate default_factory and separator at declaration ([#248](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/248)) ([0ed618f](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/0ed618ff73b3e7554abdb6e24c231c3767abdbb6))
* **loading:** validate public boolean options strictly instead of via truthiness ([#244](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/244)) ([1aeca70](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/1aeca7025f6cbfc394e6f274283c6c8639768158))
* **load:** validate load_from_dict data before field resolution ([#243](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/243)) ([68f32bf](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/68f32bfce8976b22b5452beccebdc3a3619977e0))
* **tests:** replace vacuous assertions and pin uncovered branches ([4f8cfa8](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/4f8cfa854af3238dd648958b712daf1e1878311e))
* **tests:** run every test against a cleared process environment ([#249](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/249)) ([615fe62](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/615fe6243437ed39b496e75d42c958516d391fa3))
* **validation:** unwrap SecretStr recursively when comparing collection choices ([#246](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/246)) ([609156f](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/609156fac93e23b8030ca657509e9b3d0bec2f4a))


### Documentation

* fix inaccurate examples and claims across documentation ([acb200c](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/acb200cb8ca6930ba638fcbe8541e467329ac997))


### Build System

* **deps:** bump actions/upload-pages-artifact from 5.0.0 to 5.0.1 ([#229](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/229)) ([41e50d3](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/41e50d3a8faaa7d7842493f18b72b5198bed13c0))
* **deps:** bump googleapis/release-please-action from 5.0.0 to 5.0.3 ([#227](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/227)) ([b4b4c53](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/b4b4c537e2161a7dd8f2e212113699fcedc0ce28))
* **deps:** bump googleapis/release-please-action from 5.0.3 to 5.0.4 ([#230](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/230)) ([f2bcf69](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/f2bcf69fdfcad4fc3f5f3d1dcdd0c3adcaafaf75))
* **uv:** raise tooling pin to the 0.14 series ([bccb087](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/bccb087cd2c2a5d572819d53067a04c33bfba653))

## [1.12.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.11.0...v1.12.0) (2026-12-15)


### Features

* **security:** propagate Field(sensitive=True) across nested sections ([#225](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/225)) ([e8029b6](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/e8029b693fd12d5ea1b92ea72b53be80b5a6d3ad))

## [1.11.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.10.0...v1.11.0) (2026-12-14)


### Features

* **fields:** add Field(reject_blank=True) option for str and SecretStr fields ([#223](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/223)) ([3096586](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/309658652cf8664d4ea8febe2b9c48f6a9985273))
* **types:** expose BaseDsn.params and document delimiter handling for origin checks ([#224](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/224)) ([72c4331](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/72c433146c3cb52f5e38261a0279910b35125e8d))


### Bug Fixes

* **coercion:** preserve built-in ValueError diagnostics for declarative BaseDsn subclasses ([#222](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/222)) ([9a7ae97](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/9a7ae970d746dcf2bffda1414d1025bd847789e3))
* **loading:** skip ambient DOTENV_* and ENV resolution in hermetic load_field() ([#220](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/220)) ([ea6d6f3](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/ea6d6f395092ee4fff28c339fb00ce58e13ba4d2))

## [1.10.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.9.0...v1.10.0) (2026-12-13)


### Features

* add Field(drop_empty), JSON-array warnings, Field(multiple_of), and cached_ttl ([#214](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/214)) ([77b7539](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/77b7539e6e61307ae19102576683d5dcfa12ed0c))
* **coercion:** support disjoint Literal | Scalar union types ([#213](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/213)) ([a58801d](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/a58801d6d03bfa370c08e9ff69949716dd0f696c))
* **config:** add include_dsn_credentials, aggregate with_overrides() errors, and support load_field() environ mapping ([#210](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/210)) ([7c60c2c](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/7c60c2c9423fb6649099d4ebaf561160aade8589))
* **diagnostics:** accept params LoadParams, expose EnvScanReport.sources, and surface extra_policy typo suggestions ([#211](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/211)) ([93d81a7](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/93d81a76064948fa665c87bb3fae9e2f77edd937))
* **fields:** add Path file/dir checks, env_dir resolution, SecretStr.is_blank(), and loaded_with() in post_load() ([#212](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/212)) ([b728678](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/b728678e8c018a22e53549b4d4e6c01a7571eca0))
* **types:** percent-decode DSN username and database, harden single-host authority, expose fragment, and add PostgresDsn.allow_driver ([#209](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/209)) ([bb69d2f](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/bb69d2fdb1edee49a478425fa7f4d587a9c0dfab))


### Code Refactoring

* decompose dotenvmodel/config.py and tighten test and tooling hygiene ([#207](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/207)) ([c7fa121](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/c7fa1212ab2eac0cd6280c5bb8208d487eed988a))

## [1.9.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.8.0...v1.9.0) (2026-12-12)


### Features

* **describe:** deduplicate shared env vars, forward example/description flags, and fix Markdown/HTML escaping ([#184](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/184)) ([767ac2a](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/767ac2ac5063034c332d520a9a45fd56862a8417))
* **diagnostics:** add prefix-stripped suggestions, case-folded prefix scope, and inspect_env_vars()/EnvScanReport ([#188](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/188)) ([6ca9624](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/6ca9624d7a890406812d15fb9385d5b820a58a3b))
* finalize typed Path defaults, add field_env_vars provenance, and export FieldDescription/describe_fields() ([#187](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/187)) ([1c5b94d](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/1c5b94d3ad58a04a0f908789d3d50936897d1d39))
* preserve empty DSN passwords, annotate knobs with ClassVar, enforce LPW prefix exemptions, and add extra_policy_scope ([#185](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/185)) ([80fdf43](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/80fdf434641aa370db54688a0899d53d7cd18684))
* reject unloaded Pydantic config instances, extend isolated_env(), export testing.__all__, and widen covariant container types ([#186](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/186)) ([152b317](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/152b317df8fcd1a347de14a47d461226a567bf1a))
* support load_field() snapshot reuse, load_field_with_source(), and require_explicit ([#182](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/182)) ([090a8fe](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/090a8fee5f43491d067621d9b5998de92c4d3111))

## [1.8.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.7.0...v1.8.0) (2026-12-11)


### Features

* add Field(example=...), multi-config generate_env_example(), Markdown controls, zero-dep Pydantic v2 hooks, and isolated_env() ([#162](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/162)) ([7659e96](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/7659e96abc6a124d038c04672bb7e2849c461503))
* add FieldSpec schema introspection, iter_sensitive_values, Field(metadata), extra_ignored_prefixes, and find_unknown_env_vars ([#158](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/158)) ([f8534d4](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/f8534d49e39183667c143b7e6b30d7bc40225ed3))
* add load provenance (is_loaded, fields_set, field_sources), immutable with_overrides(), layered overrides, and load_field() ([#160](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/160)) ([e9daf48](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/e9daf48ab86d9014d02bfda00d1446a2ac865c30))
* add Optional[NestedConfig], multi-alias fallback, datetime.date, temporal bounds, finiteness policy, and case-insensitive choices ([#161](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/161)) ([4ff3055](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/4ff30555e4de0a308b542f329446efe5995782eb))

## [1.7.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.6.0...v1.7.0) (2026-12-11)


### Features

* add SQLAlchemy PostgresDsn drivers, query_params, read_env_files/export_to_environ, and safe sensitive diagnostics ([#157](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/157)) ([e2e65da](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/e2e65da05be4dfd11afa98bb13f7bc7cec2cfa21))
* support PEP 695 type aliases, non-string Literals, and nested section policy inheritance ([#156](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/156)) ([fcdf6ed](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/fcdf6ed0d13309bc809353aa53d89f85da4d7bf5))


### Bug Fixes

* recursive sensitive-collection redaction, atomic reload(), and ClassVar/typing/hint fixes ([#155](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/155)) ([dc92902](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/dc9290283d0ddf49b41ea5937d398ecb5f17e02f))


### Build System

* **deps:** bump astral-sh/setup-uv from 10.4.0 to 10.4.2 ([#153](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/153)) ([8e4c74f](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/8e4c74fc8a524a5b417375043d8a8305c37ff0bb))

## [1.6.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.5.0...v1.6.0) (2026-12-10)


### Features

* **config:** allow strict extra_policy on empty-prefix root containers with prefixed child sections ([#136](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/136)) ([4168a21](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/4168a2192fa32492590293c8375ce6c143eb58a2))
* **loader:** add explicit single-file read_env_file(path) API ([#133](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/133)) ([85f712d](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/85f712d599ceed4afa92c507b31cc718c244cdc3))


### Bug Fixes

* **types:** narrow RedisDsn.port to int and reject unsafe DSN whitespace/control characters ([#135](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/135)) ([8f02061](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/8f0206112ea84b700e123310e947f45493c39cb4))

## [1.5.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.4.1...v1.5.0) (2026-12-10)


### Features

* **describe:** render scalar defaults (timedelta, datetime, Decimal, UUID) in round-trip parseable form for .env.example ([#127](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/127)) ([2b93953](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/2b939530cd00fbdbda48c0883b42ce3012a37853))

## [1.4.1](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.4.0...v1.4.1) (2026-12-10)


### Bug Fixes

* **types:** accept libpq query-parameter Unix socket and endpoint hosts in PostgresDsn ([#125](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/125)) ([9a34903](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/9a349032ab5c04f8957292512009cb3f67afd267))

## [1.4.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.3.0...v1.4.0) (2026-12-10)


### Features

* add extra_ignored_vars allowlist, whitespace scalar unset, and empty sensitive default rendering ([#120](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/120)) ([4de034a](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/4de034add54f69f3adb970f18de50347f74f5892))
* **types:** support libpq multi-host PostgresDsn and ISO-8601 durations ([#122](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/122)) ([6531108](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/65311080c6029eb778c8f00f246a29062ef480fd))

## [1.3.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.2.0...v1.3.0) (2026-12-09)


### Features

* warn on duplicate keys within a single .env file ([#113](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/113)) ([746d1f8](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/746d1f83563809e889707d2213c5ea85bb0d1a51))

## [1.2.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.1.0...v1.2.0) (2026-12-09)


### Features

* add Field(sensitive=True) masking for plain-type secret fields ([#111](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/111)) ([0f52361](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/0f5236179a48463265044b77877394823b01c782))
* class-level and per-field secret value fidelity opt-outs (url_unquote_secrets, interpolate_values) ([#110](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/110)) ([1445cc0](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/1445cc03e8b431ae544cf6f872752dcff3f70613))
* class-level env_selector_var and extra_policy unknown-key handling ([#112](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/112)) ([8807062](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/8807062e5892c70660398254d43f86baf4ba2fff))
* public env cascade resolver, cache introspection, recursive describe, and testing guide ([#108](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/108)) ([8f34ea5](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/8f34ea50806f82e489903131b544066944fb5c98))


### Bug Fixes

* **ci:** install from the pinned lockfile, not an implicit re-resolve ([f6dc887](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/f6dc8871edf45a019ab816ab3741999ab2b0517f))
* harden type parsing, numeric/DSN validation, and Pydantic validator guard ([#107](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/107)) ([4ebe4a5](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/4ebe4a58731306334bd43f7cd838512d50ba2419))
* treat empty external values as unset for non-Optional fields and support bare Json ([#109](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/109)) ([631a1a1](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/631a1a1c820049d5f8b50aafe92e15775d0f6faa))

## [1.1.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v1.0.0...v1.1.0) (2026-09-01)


### Features

* add read_environ load knob, plus typing fixes and a docs accuracy pass ([#68](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/68)) ([a061acc](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/a061acc5da4fdd7cdf131fe58f7e5281d5b85821))

## [1.0.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.6.3...v1.0.0) (2026-08-31)


### ⚠ BREAKING CHANGES

* a string default containing ${VAR} text resolves at load time instead of being taken literally; an unset reference yields "" where the raw ${...} text was kept before.
* load()/reload()/cached() no longer mutate os.environ — call python-dotenv load_dotenv() yourself if you relied on injection. override default flipped True -> False; real env vars now beat .env files unless override=True or DOTENV_OVERRIDE=true. load_env_files() removed in favor of read_env_files(), a pure reader returning a DotenvLayer (later file wins, bare keys left unset like load_dotenv()). loaded_with() returns LoadParams instead of a 3-tuple and raises RuntimeError on instances never loaded from the environment. boolean load params are now bool | None with DOTENV_OVERRIDE/DOTENV_READ_DOTFILES/DOTENV_LOAD_LOCAL env-var overrides (unrecognized values warn and fall back to the default). .local files are skipped by default when env is test (case-insensitive) — extending the Next.js/dotenv-flow rule, which skips only .env.local in test, to all .local files, because a gitignored .env.test.local must not decide test outcomes either (load_local=True or DOTENV_LOAD_LOCAL=true restores them).

### Features

* field_validator decorator with before and after modes ([#65](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/65)) ([f50b97d](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/f50b97dd08521f07a50905e3f4ff000483be6bd5))
* interpolate references in string defaults ([#62](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/62)) ([27ec71d](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/27ec71d074e5ce4baebfc51db5f7d9ac4911b362))
* resolve config without mutating os.environ ([#60](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/60)) ([15b6386](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/15b6386fe93b3f6451f6f80c022b5d371aad73e4))


### Bug Fixes

* compare unwrapped secrets against choices ([#63](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/63)) ([c7abdeb](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/c7abdeb1fabeb2a7948b718de28ee9a2d0b7f672))


### Continuous Integration

* pin actions, gate publishing, trim permissions, lock the sdist ([#64](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/64)) ([1c382b3](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/1c382b3eff0e82f2b6c33140bb2753350076c24c))

## [0.6.3](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.6.2...v0.6.3) (2026-07-28)


### Bug Fixes

* reload() must update the instance's recorded load arguments ([#56](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/56)) ([a293461](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/a2934612da52130cc539be65bd1fe196a4381dde))

## [0.6.2](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.6.1...v0.6.2) (2026-07-28)


### Bug Fixes

* warn on cached() argument disagreement, not on non-default args ([#54](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/54)) ([ba80777](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/ba80777e7486797d8a33d27b124b069f90664de6))

## [0.6.1](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.6.0...v0.6.1) (2026-07-27)


### Bug Fixes

* eliminate cross-class reentrancy deadlock in cached() locking ([#52](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/52)) ([592297a](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/592297a1823b2c26b00f974882834e5ace8bc968))

## [0.6.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.5.4...v0.6.0) (2026-07-27)


### Features

* add cached() / reset_cached() / cached_override() singleton accessor ([#51](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/51)) ([638f8cc](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/638f8cc8515398ad983bc321dd906effe4df17f8))


### Continuous Integration

* bump setup-uv to v9.0.0 ([#48](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/48)) ([21bcc4f](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/21bcc4f96d16a1e075d3c59ba3291cb1f9af32d6))

## [0.5.4](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.5.3...v0.5.4) (2026-07-22)


### Continuous Integration

* local self-contained publish workflow with attestations off ([#46](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/46)) ([1f72487](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/1f724876329ef4244c78289d7524254405b4cc10))

## [0.5.3](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.5.2...v0.5.3) (2026-07-22)


### Continuous Integration

* publish via centralized reusable workflow ([#44](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/44)) ([d653161](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/d653161cc426161838580bd0772ebb65b488198f))

## [0.5.2](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.5.1...v0.5.2) (2026-07-22)


### Continuous Integration

* standardize publish workflow on org template (pypa action, conditional attestations) ([#42](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/42)) ([32960d4](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/32960d404867e044b9287644319de805459e15df))

## [0.5.1](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.5.0...v0.5.1) (2026-07-22)


### Continuous Integration

* activate release-please manifest mode; fix stale version seeds ([#40](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/40)) ([91fb40a](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/91fb40acb5a176b8dcb8a269c008f4ca7c5c7219))

## [0.5.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.4.0...v0.5.0) (2026-07-21)


### Features

* add post_load hook for cross-field validation and normalization ([78bcef1](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/78bcef18b90354ea29050f30c8548a193e78c0e3))
* add post_load hook for cross-field validation and normalization ([#39](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/39)) ([39241ed](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/39241ed09ca416c38869076cfe6e22a7c94b2d95))


### Bug Fixes

* mask hook-authored constraint in sensitive validator errors ([6f99371](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/6f99371c5038d60020c68524c05f766d1bfc0ddd))


### Documentation

* correct post_load raise-propagation boundary, document partial reload ([9ec9a00](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/9ec9a00fdfb0e2d455830690489d4c7b5215a92c))
* document post_load cross-field validation hook ([536c981](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/536c981b201d169a219c49af16e45cdd92202443))
* post_load discoverability and secrets-warning scope ([895566e](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/895566e365c1d32952b06d59e4063cf7cf2ace8c))
* qualify post_load claims for validate=False and reload paths ([0786c8d](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/0786c8da115e2d033cad278a97557425ffad4c63))
* qualify post_load raise propagation for nested ValidationError ([40416b6](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/40416b69c15e33b3234fd8ee6531a743589f4e27))

## [0.4.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.3.2...v0.4.0) (2026-07-20)


### Features

* add strip, starts_with/ends_with, and custom validator hook to Field ([#36](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/36)) ([8e4210e](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/8e4210e80e5888ef0b769bbf966f486c7b4b526e))

## [0.3.2](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.3.1...v0.3.2) (2026-07-15)


### Bug Fixes

* resolve nested DotEnvConfig field defaults not being loaded ([#34](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/34)) ([4a3bb88](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/4a3bb8864dad044977d7b72be41e15307fff8f4d))

## [0.3.1](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.3.0...v0.3.1) (2026-07-13)


### Bug Fixes

* redact credentials in DSN repr, errors, docs, and secret exception chains ([#29](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/29)) ([cfdd218](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/cfdd218ff157d41f7af06c1beaf4c539080fa2dd))

## [0.3.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.2.0...v0.3.0) (2026-07-09)


### Features

* release readiness for public open-source release ([#20](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/20)) ([43937d0](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/43937d06faeb5b687b545daefc4166aa17612a18))

## [0.2.0](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.1.1...v0.2.0) (2025-12-05)


### Features

* add describe functionality for configuration classes and related tests ([#6](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/6)) ([49767ea](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/49767ea34e8216706a0071072cb92452890451f3))

## [0.1.1](https://github.com/AZX-PBC-OSS/dotenvmodel/compare/v0.1.0...v0.1.1) (2025-12-05)


### Bug Fixes

* update PyPI publishing workflow configuration ([f854abb](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/f854abb08272c51e1a872d4062230f8b2e7d5c21))
* update PyPI publishing workflow configuration ([8c3ed30](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/8c3ed301b7aa3fffcffb2343a0f194cce639832a))

## 0.1.0 (2025-12-05)


### Features

* v0.1.0 - Complete type-safe environment configuration library ([#1](https://github.com/AZX-PBC-OSS/dotenvmodel/issues/1)) ([7e9b2a9](https://github.com/AZX-PBC-OSS/dotenvmodel/commit/7e9b2a9cf01db778b0855df40745eac1d2134de5))

## [0.1.0] - 2025-12-05

### Added

- **Core Configuration System**
  - `DotEnvConfig` base class with metaclass-based field discovery
  - Type-safe field definitions with full IntelliSense support
  - Automatic type coercion for common Python types

- **Type Support**
  - Basic types: `str`, `int`, `float`, `bool`, `Path`
  - Collection types: `list`, `set`, `tuple`, `dict`
  - Special types: `UUID`, `Decimal`, `datetime`, `timedelta`
  - URL/DSN types: `HttpUrl`, `PostgresDsn`, `RedisDsn`
  - Security: `SecretStr` for sensitive values
  - Flexible: `Json[T]` for typed JSON parsing

- **Validation**
  - Numeric constraints: `ge`, `le`, `gt`, `lt`
  - String constraints: `min_length`, `max_length`, `regex`
  - Choice validation
  - Collection size constraints: `min_items`, `max_items`
  - UUID version validation

- **Environment Management**
  - Automatic .env file loading with cascading (`.env`, `.env.{env}`, `.env.{env}.local`)
  - Support for multiple environments (dev, prod, test, staging)
  - Custom .env file locations via `env_dir` parameter
  - Override control with `override` parameter

- **Advanced Features**
  - **Configuration Reload**: `reload()` method to update config at runtime without creating new instances
  - **Environment Prefixes**: Class-level `env_prefix` to namespace environment variables
  - Field aliases for environment variable names
  - Default values and factories
  - Optional fields with proper None handling

- **Developer Experience**
  - Comprehensive error messages with helpful hints
  - Optional logging support for debugging
  - `load_from_dict()` for testing without environment variables
  - Helper methods: `dict()`, `get()`, `__repr__()`

- **Testing & Quality**
  - 315 comprehensive tests
  - 98% code coverage
  - Full type safety with py.typed marker
  - Linting with ruff
  - CI/CD ready configuration

- **Documentation**
  - Comprehensive README with examples
  - Type safety and IntelliSense documentation
  - Complete API documentation
  - Advanced usage patterns and best practices

### Changed

- N/A (initial release)

### Deprecated

- N/A (initial release)

### Removed

- N/A (initial release)

### Fixed

- N/A (initial release)

### Security

- No known security issues

[0.1.0]: https://github.com/AZX-PBC-OSS/dotenvmodel/releases/tag/v0.1.0
