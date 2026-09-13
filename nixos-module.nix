# NixOS module exposing bgremove as a systemd service.
#
# Enable with, e.g.:
#   services.bgremove = {
#     enable = true;
#     nginx = {
#       enable = true;
#       fqdn = "bgremove.example.com";
#       enableACME = true;   # Let's Encrypt cert + force HTTPS
#     };
#   };
#
# `self` is this flake, used to default the package to the flake's build.
{ self }:
{ config, lib, pkgs, ... }:

let
  cfg = config.services.bgremove;
  # nginx must proxy to a reachable address; 0.0.0.0 isn't connectable.
  proxyHost = if cfg.host == "0.0.0.0" then "127.0.0.1" else cfg.host;
in
{
  options.services.bgremove = {
    enable = lib.mkEnableOption "the bgremove background-removal web service";

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      defaultText = lib.literalExpression "bgremove flake package";
      description = "The bgremove package to run.";
    };

    host = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "Address the web server binds to.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8000;
      description = "Port the web server listens on.";
    };

    openFirewall = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Open {option}`port` in the firewall.";
    };

    models = lib.mkOption {
      type = lib.types.listOf (lib.types.enum [
        "u2net"
        "u2netp"
        "u2net_human_seg"
        "isnet-general-use"
        "silueta"
      ]);
      default = [ ];
      example = [ "u2netp" "silueta" ];
      description = ''
        Models this deployment will serve. Empty (the default) means all of
        them.

        Only one model session is resident at a time, so the *heaviest*
        reachable model sets the memory floor -- and the web UI lets any visitor
        pick one. On a memory-tight host, leaving every model enabled means a
        single dropdown change can swap a 4.5 MB `u2netp` for a 178 MB
        `isnet-general-use`, which is why narrowing this list is what makes
        {option}`memoryMax` an ceiling you can actually hold.

        Approximate on-disk weights: `u2netp` 4.5 MB, `silueta` 44 MB, `u2net`
        and `u2net_human_seg` 176 MB, `isnet-general-use` 178 MB. The UI prunes
        its dropdown to this list.
      '';
    };

    defaultModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "u2netp";
      description = ''
        Model warmed at startup and used when a request does not name one.
        Defaults to `u2net`, or -- when that is excluded by {option}`models` --
        the first entry of that list.
      '';
    };

    maxConcurrency = lib.mkOption {
      type = lib.types.ints.positive;
      default = 1;
      description = ''
        How many images may be segmented at the same time.

        Peak memory scales with this number, not with the request rate: each
        in-flight image allocates several full-resolution buffers on top of the
        ~400 MB resident baseline (model weights + onnxruntime + numpy/scipy).
        Inference is CPU-bound, so raising this does not increase throughput on
        a small machine -- it only raises the peak. Leave at 1 unless the host
        has cores and RAM to spare.
      '';
    };

    maxQueue = lib.mkOption {
      type = lib.types.ints.positive;
      default = 8;
      description = ''
        How many requests may wait for a free slot before the service starts
        answering 503 (with `Retry-After`) instead of queueing. Bounds how much
        work can pile up behind a slow request.
      '';
    };

    maxPixels = lib.mkOption {
      type = lib.types.ints.positive;
      default = 16000000;
      description = ''
        Largest image, in pixels, that is segmented at full resolution. The
        upload limit is in bytes, but memory cost scales with *decoded* pixels:
        a 25 MB JPEG can hold 100+ megapixels, i.e. ~400 MB per RGBA copy.
        Anything above this is downscaled first.

        Measured against the ~400 MB idle baseline: a 12 MP image peaks around
        1.2 GB total and a 24 MP one around 1.7 GB. 16 MP comfortably covers
        phone photos (typically 12 MP) while keeping the peak bounded.
      '';
    };

    maxUploadMB = lib.mkOption {
      type = lib.types.ints.positive;
      default = 25;
      description = ''
        Largest upload accepted, in megabytes. Also becomes nginx's
        `client_max_body_size`, so the two can never disagree and produce a 413
        from the proxy that the app would have accepted.

        This bounds bytes, not decoded pixels -- {option}`maxPixels` is what
        actually bounds memory. Lowering it on a small host mainly shrinks the
        transient buffer each in-flight request holds.
      '';
    };

    threads = lib.mkOption {
      type = lib.types.nullOr lib.types.ints.positive;
      default = null;
      example = 4;
      description = ''
        Value for `OMP_NUM_THREADS`, which rembg passes to onnxruntime as both
        `inter_op_num_threads` and `intra_op_num_threads`. Unset, onnxruntime
        spawns one thread per core, and every thread gets its own malloc arena.
        Pin it on many-core machines to keep memory predictable.
      '';
    };

    memoryHigh = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = "70%";
      example = "3G";
      description = ''
        systemd {option}`MemoryHigh` for the service: a soft limit above which
        the kernel throttles the cgroup and reclaims aggressively. Accepts a
        size (`"3G"`) or a percentage of physical RAM. Set to `null` to
        disable.
      '';
    };

    memorySwapMax = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "512M";
      description = ''
        systemd {option}`MemorySwapMax`: how much swap this service may use.

        Worth bounding on a swap-backed host. Swap is what lets a brief spike
        survive instead of being killed, but inference touches its working set
        constantly, so a request that genuinely runs from swap takes minutes and
        drags the whole box with it. A small allowance absorbs spikes; an
        unbounded one lets bgremove thrash. `null` leaves it to systemd.
      '';
    };

    memoryMax = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = "85%";
      example = "4G";
      description = ''
        systemd {option}`MemoryMax` for the service: the hard cap. Past this the
        kernel OOM-kills *this service* (which then restarts) rather than
        letting the host's global OOM killer pick a victim -- which is how a
        runaway bgremove takes down unrelated services on the same box.

        Accepts a size (`"4G"`) or a percentage of physical RAM; the percentage
        default scales with the host instead of assuming its size. Note the
        service needs roughly 1.2 GB to serve a 16 MP image at all, so on a
        very small VPS lower {option}`maxPixels` rather than relying on this.
        Raise it if you raise {option}`maxConcurrency`; `null` disables it.
      '';
    };

    nginx = {
      enable = lib.mkEnableOption "an nginx reverse-proxy virtualHost for bgremove";

      fqdn = lib.mkOption {
        type = lib.types.str;
        default = "";
        example = "bgremove.example.com";
        description = ''
          Fully-qualified domain name for the nginx virtualHost that proxies to
          the bgremove service.
        '';
      };

      enableACME = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = ''
          Obtain a Let's Encrypt certificate for {option}`fqdn` via ACME and
          redirect HTTP to HTTPS. Requires accepting the ACME terms elsewhere
          (e.g. {option}`security.acme.acceptTerms`).
        '';
      };

      forceSSL = lib.mkOption {
        type = lib.types.bool;
        default = cfg.nginx.enableACME;
        defaultText = lib.literalExpression "config.services.bgremove.nginx.enableACME";
        description = "Only serve over HTTPS (redirect HTTP).";
      };
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.bgremove = {
      description = "bgremove background-removal web service";
      wantedBy = [ "multi-user.target" ];
      # First request for a model downloads it (~170 MB), so we need network.
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];

      environment = {
        BGREMOVE_HOST = cfg.host;
        BGREMOVE_PORT = toString cfg.port;
        # rembg caches downloaded models here; keep it in the service state dir.
        U2NET_HOME = "/var/lib/bgremove/models";
        # numba (via pymatting, for alpha matting) needs a writable cache dir;
        # the package ships in the read-only Nix store. Persist it in state.
        NUMBA_CACHE_DIR = "/var/lib/bgremove/numba-cache";

        # Memory containment. The service is resident-heavy by design (~400 MB
        # once the model is loaded) and each in-flight image adds several
        # hundred MB on top, so the number of *simultaneous* segmentations is
        # what decides whether the host survives a burst of users.
        BGREMOVE_MAX_CONCURRENCY = toString cfg.maxConcurrency;
        BGREMOVE_MAX_QUEUE = toString cfg.maxQueue;
        BGREMOVE_MAX_PIXELS = toString cfg.maxPixels;
        BGREMOVE_MAX_UPLOAD_MB = toString cfg.maxUploadMB;
      } // lib.optionalAttrs (cfg.models != [ ]) {
        BGREMOVE_MODELS = lib.concatStringsSep "," cfg.models;
      } // lib.optionalAttrs (cfg.defaultModel != null) {
        BGREMOVE_DEFAULT_MODEL = cfg.defaultModel;
      } // {

        # glibc gives every thread its own malloc arena (up to 8x cores) and
        # never shrinks them, which inflates RSS on a threaded server. Read at
        # startup, so it has to be set here rather than from Python.
        MALLOC_ARENA_MAX = "2";
      } // lib.optionalAttrs (cfg.threads != null) {
        # rembg forwards this to onnxruntime as inter/intra_op_num_threads.
        OMP_NUM_THREADS = toString cfg.threads;
      };

      serviceConfig = {
        ExecStart = lib.getExe' cfg.package "bgremove-web";
        DynamicUser = true;
        StateDirectory = "bgremove";
        Restart = "on-failure";

        # Contain the service in its own cgroup so a runaway image can never
        # make the kernel's global OOM killer pick a victim elsewhere on the
        # host. Past MemoryMax it is this unit that dies, and Restart brings it
        # straight back.
        MemoryAccounting = true;
        OOMPolicy = "continue";

        # Hardening.
        NoNewPrivileges = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
        RestrictNamespaces = true;
        LockPersonality = true;
        MemoryDenyWriteExecute = false; # onnxruntime needs W^X exceptions
      }
      // lib.optionalAttrs (cfg.memoryHigh != null) { MemoryHigh = cfg.memoryHigh; }
      // lib.optionalAttrs (cfg.memoryMax != null) { MemoryMax = cfg.memoryMax; }
      // lib.optionalAttrs (cfg.memorySwapMax != null) {
        MemorySwapMax = cfg.memorySwapMax;
      };
    };

    # Open the service port directly when requested, and 80/443 when nginx
    # fronts it (a single definition — the attribute can't be set twice).
    networking.firewall.allowedTCPPorts =
      lib.optional cfg.openFirewall cfg.port
      ++ lib.optionals cfg.nginx.enable ([ 80 ] ++ lib.optional cfg.nginx.forceSSL 443);

    assertions = [
      {
        assertion = cfg.nginx.enable -> cfg.nginx.fqdn != "";
        message = "services.bgremove.nginx.fqdn must be set when nginx is enabled.";
      }
      {
        assertion =
          (cfg.defaultModel != null && cfg.models != [ ])
          -> lib.elem cfg.defaultModel cfg.models;
        message =
          "services.bgremove.defaultModel (${toString cfg.defaultModel}) must be one of "
          + "services.bgremove.models (${lib.concatStringsSep ", " cfg.models}).";
      }
    ];

    # Everything we contribute to services.nginx is set at default priority
    # (lib.mkDefault) so it merges with — and never overrides — nginx/ACME
    # config you already provide. Override any of these in your own config and
    # your value wins.
    services.nginx = lib.mkIf cfg.nginx.enable {
      enable = lib.mkDefault true;
      recommendedProxySettings = lib.mkDefault true;
      virtualHosts.${cfg.nginx.fqdn} = {
        enableACME = lib.mkDefault cfg.nginx.enableACME;
        forceSSL = lib.mkDefault cfg.nginx.forceSSL;
        locations."/" = {
          proxyPass = lib.mkDefault "http://${proxyHost}:${toString cfg.port}";
          # Match the app's upload limit so nginx doesn't 413 an image the app
          # would have accepted.
          extraConfig = lib.mkDefault
            "client_max_body_size ${toString cfg.maxUploadMB}m;";
        };
      };
    };
  };
}
