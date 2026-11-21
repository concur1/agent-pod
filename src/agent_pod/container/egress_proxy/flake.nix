{
  description = "agent-pod egress proxy image";

  # Same input as the bundled agent flakes (and the same lock), so the proxy's
  # python shares their nix store and builds from cache.
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      app = pkgs.runCommand "agent-pod-egress-proxy" { } ''
        mkdir -p $out/app
        cp ${./proxy.py} $out/app/proxy.py
      '';
    in
    {
      # Nothing but a minimal python and the stdlib-only proxy: no shell, no
      # package manager, no other tools for a compromised proxy to use.
      packages.${system}.image = pkgs.dockerTools.buildLayeredImage {
        name = "agent-pod/egress";
        tag = "spike";
        contents = [ app ];
        config = {
          Entrypoint = [ "${pkgs.python3Minimal}/bin/python3" "-I" "/app/proxy.py" ];
          Env = [ "LOG_DIR=/log" ];
        };
      };
    };
}
