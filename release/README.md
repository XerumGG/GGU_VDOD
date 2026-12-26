# Desktop release configuration

`public-client-config.json` contains the HTTPS Supabase endpoint and **publishable
client key** intentionally distributed with AMEBA Studio. This is client
configuration, not a server credential. Never add service-role keys, secret keys,
user tokens, cookies, or private environment files here.

GitHub Actions runs `scripts/prepare_release_config.py` before PyInstaller. The
script validates the public fields and generates the ignored
`src/ggu_vdod/config/_build_supabase.py` module that the existing spec includes.
This lets the packaged sign-in screen work without requiring users to create an
environment file. Runtime authentication and database access controls remain
responsible for authorization.

The local `build_exe.ps1` workflow continues to use its existing environment/local
configuration. When changing the public release endpoint or key, update this
manifest deliberately and verify sign-in against the intended project.
