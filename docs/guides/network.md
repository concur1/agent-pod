---
title: How to allow network access
---

# How to allow network access

By default an agent has unrestricted outbound network. Setting
`network: {mode: allowlist}` limits it to the hosts it needs to run — its model
API — and nothing else: no package registries, no GitHub, no arbitrary
websites. This guide shows how to turn the allowlist on and open up exactly
what a project needs.

## Turn the allowlist on

Set it in a repo's `.agent-pod.yaml` to restrict every session in that repo
(it wins over the global `~/.agent-pod.yaml`):

```yaml title=".agent-pod.yaml"
network:
  mode: allowlist
```

or on a profile, to restrict only sessions run with it (`ap run locked`):

```yaml title="~/.agent-pod.yaml"
profiles:
  locked:
    network:
      mode: allowlist
      allow: [pypi.org]
```

## Allow a host

With `mode: allowlist` set, add it to `network.allow` in the project's `.agent-pod.yaml` (or the global
config, for every project):

```yaml title=".agent-pod.yaml"
network:
  allow:
    - api.deepseek.com          # (1)!
    - "*.pythonhosted.org"      # (2)!
```

1. An exact hostname.
2. Any subdomain of `pythonhosted.org` (but not `pythonhosted.org` itself). Quote
   entries starting with `*` so YAML reads them as strings.

Entries must be hostnames: IP addresses, ports, URLs and a bare `*` are
rejected when the config loads. The change applies from the next `ap run`;
check it with `ap plan`, whose network section lists every allowed host.

!!! warning "`allow` replaces, it doesn't add"
    Unlike `files` and `extra_packages`, a profile's `network.allow` **replaces**
    the top-level one. A profile that needs one more host must repeat the
    top-level hosts too. Setting only `network.mode` in a profile keeps the
    top-level `allow`.

## Find out what was blocked

You rarely need to guess. When the agent exits, `ap` prints what the proxy
refused, with a snippet to paste:

```text
Blocked egress this session: pypi.org (14x), files.pythonhosted.org (9x)
To allow, add to .agent-pod.yaml:  network: {allow: [pypi.org, files.pythonhosted.org]}
```

While it runs, a blocked request fails with
`403 Blocked by agent-pod: add <host> to network.allow in .agent-pod.yaml`,
and the agent can read every refusal in `/run/agent-pod/egress/denied.log`.
Some clients show only the status — curl prints `CONNECT tunnel failed,
response 403` unless run with `-v` — so the log is the reliable place to look. Its
instructions tell it to check there and either propose the config change (as a
commit) or ask you.

Two other refusals can appear in the log, and neither can be allowlisted:

- **`PRIVATE`** — the host resolved to a loopback, LAN, link-local or cloud
  metadata address. The proxy never connects to those, so an allowed name can't
  be used to reach your machine or network.
- **`UNRESOLVED`** — the name doesn't resolve.

## Common hosts

In `allowlist` mode none of these is allowed until you add it.

| Need | Hosts |
|---|---|
| Python packages (pip, uv) | `pypi.org`, `files.pythonhosted.org` |
| npm | `registry.npmjs.org` |
| GitHub over HTTPS | `github.com`, `codeload.github.com`, `objects.githubusercontent.com` |
| Nix binary cache | `cache.nixos.org` |
| DeepSeek | `api.deepseek.com` |
| Scaleway Generative APIs | `api.scaleway.ai` |

Downloads often redirect to CDN hosts; after a first failed run, the exit
summary names exactly which to add.

claude's own hosts (`api.anthropic.com`, and `mcp-proxy.anthropic.com` for
claude.ai connectors) are always allowed. pi and opencode talk only to the
provider you configure, so allow that provider's API host.

## Tools that don't use the proxy

The sandbox has no DNS and no direct route out; only clients that honour
`HTTPS_PROXY`/`HTTP_PROXY` (set automatically) get through. Most HTTP
clients, package managers and git over HTTPS do. Ones that resolve names
themselves — SSH (`git@github.com:` remotes), raw sockets, a tool that ignores
proxy variables — fail with a DNS or connection error, and don't appear in the
refusal log. Use HTTPS remotes and proxy-aware tools.

## Turn filtering off

```yaml
network:
  mode: full    # unrestricted outbound network (the default)
# mode: none    # no network at all
```

If the allowlist is on at the top level, `full` in one profile is the escape
hatch for a tool that can't work through a proxy.

See [Network egress](../explanation/network.md) for how the allowlist is
enforced and what it does and doesn't protect against.
