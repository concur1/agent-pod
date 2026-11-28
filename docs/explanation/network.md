---
title: Network egress
---

# Network egress

How the network allowlist (`network: {mode: allowlist}`; the default is
`full`, unrestricted) is enforced, and what it does and doesn't protect.

## Why filter at all

An agent reads untrusted text — web pages, issues, dependency READMEs — and
some of it may be written to steer it. With unrestricted network, a steered
agent can send your code or credentials anywhere. With an allowlist, the set of
places data can go is short and chosen by you.

## How it's enforced

Each session gets its own podman network, created `--internal --disable-dns`:

- **no route out** — the network has no gateway, so packets to the internet
  (or your LAN, or the host) go nowhere;
- **no DNS** — there's no resolver on the network at all, so DNS can't be used
  to smuggle data out either.

The agent's container joins only that network. Its single way out is an
**egress proxy** container attached to both that network (at a fixed address)
and podman's normal one. The agent's `HTTPS_PROXY`/`HTTP_PROXY` point at it.

The proxy is a small stdlib-only Python program in its own minimal image (no
shell, no other tools). For every request it:

1. checks the requested hostname against the agent's required hosts plus
   `network.allow` — otherwise refuses with a 403 that names the fix;
2. resolves the name itself and requires **every** address to be public —
   refusing loopback, private, link-local and metadata addresses even for an
   allowed name, so DNS tricks can't aim it at your machine or network;
3. connects to the exact address it checked, then relays the encrypted
   connection without inspecting it.

It listens only on the internal network, so other containers on your machine
can't use it, and it's removed with the session (or swept up by the next
`ap run` if `ap` was killed).

This design is the result of a spike on rootless podman with netavark and
pasta, which settled that: the internal network must have DNS disabled
(podman's resolver never answers external names on an internal network, and
`--dns` only sets its upstreams); without DNS the network has no gateway, so
the proxy gets a static address from the subnet; and the proxy itself
resolves through pasta's forwarder, so your host's resolver (VPN included) is
used.

## What it doesn't protect against

- **Allowed hosts are still exits.** Anything the agent can reach, it can send
  data to — including the model API, which every agent needs. Keep `allow`
  short, and prefer specific hosts over `*.` wildcards on shared platforms.
- **The proxy doesn't decrypt traffic.** It decides by hostname and address;
  it can't see paths, so allowing `github.com` allows all of GitHub.
- **Domain fronting.** On a CDN that serves many sites, a client can connect to
  an allowed name and ask for a different site inside the encrypted
  connection. Avoid allowlisting broad CDN wildcards.
- **Non-proxy traffic just fails.** Tools that bypass the proxy can't get out,
  which is safe but can be confusing; see
  [the how-to](../guides/network.md#tools-that-dont-use-the-proxy).

`network: {mode: full}`, the default, turns all of this off. `mode: none` goes further and
gives the agent no network at all.
