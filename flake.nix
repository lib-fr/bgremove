{
  description = "bgremove — remove the background from a picture (CLI + web), powered by local ML (rembg).";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
    nix2container.url = "github:nlewo/nix2container";
    nix2container.inputs.nixpkgs.follows = "nixpkgs";
  };

  outputs = { self, nixpkgs, flake-utils, nix2container }:
    (flake-utils.lib.eachDefaultSystem (system:
      let
        # allowUnfree is needed for the CUDA packages used by the gpu shell.
        pkgs = import nixpkgs {
          inherit system;
          config.allowUnfree = true;
        };

        # Native libraries the pip wheels (numpy, onnxruntime) load at runtime.
        # On NixOS these are not on the default loader path, so we expose them
        # via LD_LIBRARY_PATH below.
        baseLibs = [
          pkgs.stdenv.cc.cc.lib # libstdc++.so.6
          pkgs.zlib
          pkgs.glib
        ];

        # CUDA runtime libs needed by onnxruntime-gpu's CUDA execution provider
        # (libcublasLt/libcublas, libcudart, libcudnn, libcufft, libcurand).
        cuda = pkgs.cudaPackages;
        cudaLibs = [
          cuda.libcublas
          cuda.cuda_cudart
          cuda.cudnn
          cuda.libcufft
          cuda.libcurand
        ];

        mkDevShell = libs: pkgs.mkShell {
          packages = [
            pkgs.python3
            pkgs.python3Packages.pip
            pkgs.python3Packages.venvShellHook
          ];

          venvDir = "./.venv";
          buildInputs = libs;
          LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath libs;

          postVenvCreation = ''
            pip install --upgrade pip
            pip install -e ".[dev]"
          '';

          postShellHook = ''
            echo "bgremove dev shell ready — try:  bgremove --help   |   bgremove-web   |   pytest"
          '';
        };
        bgremove = pkgs.python3Packages.callPackage ./package.nix { };

        # Container image built with nix2container. Runs the web server on
        # 0.0.0.0:8000; models download to /models on first request (needs
        # network + CA certs, both provided).
        n2c = nix2container.packages.${system}.nix2container;
        container = n2c.buildImage {
          name = "ghcr.io/lib-fr/bgremove";
          tag = "latest";
          config = {
            Cmd = [ "${bgremove}/bin/bgremove-web" ];
            ExposedPorts = { "8000/tcp" = { }; };
            Env = [
              "BGREMOVE_HOST=0.0.0.0"
              "BGREMOVE_PORT=8000"
              "U2NET_HOME=/models"
              "HOME=/tmp"
              # numba (pymatting, for alpha matting) needs a writable cache dir.
              "NUMBA_CACHE_DIR=/tmp/numba-cache"
              "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
            ];
          };
        };

        # The Cabanon app's image (cabanon/): the same server, with its models
        # inside, since the app runs read-only and without the network.
        rembgModel = name: hash: {
          name = "${name}.onnx";
          path = pkgs.fetchurl {
            url = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/${name}.onnx";
            inherit hash;
          };
        };
        cabanonModels = pkgs.linkFarm "bgremove-models" [
          (rembgModel "u2net" "sha256-jRDS87t1rjttUnx3lE/F59zZSymAnUenOaenKKkStJE=")
          (rembgModel "isnet-general-use" "sha256-YJIOmcRUZPK6V77irQjJGaUrv4UnOelpR/u0NYwNlko=")
          (rembgModel "u2net_human_seg" "sha256-AetqKaXE2O2zC1atrZuzoqBTUzjkgHJKIT4Kz9LRxzw=")
        ];
        cabanonContainer = n2c.buildImage {
          name = "localhost/cabanon-bgremove";
          tag = bgremove.version;
          # The models apart, so a new version of the app does not copy them again.
          layers = [ (n2c.buildLayer { deps = [ cabanonModels ]; }) ];
          config = {
            Cmd = [ "${bgremove}/bin/bgremove-web" ];
            ExposedPorts = { "8000/tcp" = { }; };
            User = "65532:65532";
            Env = [
              "BGREMOVE_HOST=0.0.0.0"
              "BGREMOVE_PORT=8000"
              "BGREMOVE_MODELS=u2net,isnet-general-use,u2net_human_seg"
              "BGREMOVE_MAX_CONCURRENCY=1"
              # Leaves room in the 3 GB the manifest gives; 12 MP needs over 6.
              "BGREMOVE_MATTING_MAX_PIXELS=2000000"
              "OMP_NUM_THREADS=2"
              "U2NET_HOME=${cabanonModels}"
              "HOME=/tmp"
              "NUMBA_CACHE_DIR=/tmp/numba-cache"
              "BGREMOVE_QUOTA_DB=/data/quota.db"
            ];
          };
        };
        # As one file, for `cabanon-podman load -i`.
        cabanonImage = pkgs.runCommand "cabanon-bgremove-${bgremove.version}.tar" { } ''
          ${nix2container.packages.${system}.skopeo-nix2container}/bin/skopeo \
            --insecure-policy --tmpdir "$TMPDIR" copy \
            nix:${cabanonContainer} \
            docker-archive:$out:localhost/cabanon-bgremove:${bgremove.version}
        '';
      in
      {
        # Packaged app (no pip / no LD_LIBRARY_PATH needed): nix build
        packages.default = bgremove;
        packages.bgremove = bgremove;
        packages.container = container;
        packages.cabanon-image = cabanonImage;

        # nix run            -> the web server
        # nix run .#bgremove -> the CLI
        apps.default = {
          type = "app";
          program = "${bgremove}/bin/bgremove-web";
        };
        apps.bgremove = {
          type = "app";
          program = "${bgremove}/bin/bgremove";
        };

        # CPU shell (default): nix develop
        devShells.default = mkDevShell baseLibs;

        # GPU shell: nix develop .#gpu  (adds the CUDA libs to LD_LIBRARY_PATH).
        # Install the GPU runtime into the venv with: pip install -e ".[gpu]"
        devShells.gpu = mkDevShell (baseLibs ++ cudaLibs);
      }))
    // {
      # NixOS module (system-independent): add to a host's imports and set
      # services.bgremove.enable = true;
      nixosModules.default = import ./nixos-module.nix { inherit self; };
    };
}
