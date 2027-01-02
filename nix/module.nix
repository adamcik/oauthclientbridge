# The flake supplies the default matching package set for each instance.
{appPackages}: {
  config,
  lib,
  ...
}: let
  inherit (lib) mkOption types;
  cfg = config.services.oauthclientbridge;
  instances = cfg.instances;
  unitName = name: "oauthclientbridge-${name}";
  reserved = ["DB_DATABASE" "PROMETHEUS_MULTIPROC_DIR" "PYTHONDONTWRITEBYTECODE" "CREDENTIALS_DIRECTORY"];
  credentialNames = ["OAUTH_CLIENT_SECRET" "BRIDGE_SESSION_SECRET" "BRIDGE_METRICS_TOKEN" "SENTRY_DSN"];
  isRuntimeFile = path: lib.hasPrefix "/" path && !(lib.hasPrefix "/nix/store/" path);
  instanceOptions = {
    name,
    config,
    ...
  }: {
    options = {
      packages = mkOption {
        type = types.submodule {
          options = lib.genAttrs ["web" "management" "assets"] (component:
            mkOption {
              type = types.package;
              description = "Matching ${component} package for this instance.";
            });
        };
        default = {inherit (appPackages) web management assets;};
        defaultText = lib.literalExpression "{ inherit (appPackages) web management assets; }";
        description = ''
          Matching web, management, and assets packages from one application revision.
          Override the complete set to run a different revision for this instance only.
        '';
      };
      environmentFile = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          Optional absolute runtime path to a root-owned systemd EnvironmentFile.
          Retained for compatibility; prefer credentials for secrets. Do not use
          a Nix path or put secret values in the store.
        '';
      };
      credentials = mkOption {
        type = types.attrsOf types.str;
        default = {};
        description = ''
          Decrypted sops-nix secret paths keyed by ${lib.concatStringsSep ", " credentialNames}.
          systemd loads private copies for web and management units; the application
          reads them without exporting their contents. Use runtime path strings,
          not Nix path literals that copy secrets into the store.
        '';
      };
      environment = mkOption {
        type = types.attrsOf types.str;
        default = {};
        description = "Non-secret application environment settings. The runtime file takes precedence.";
      };
      socketPath = mkOption {
        type = types.str;
        readOnly = true;
        default = "/run/oauthclientbridge/${name}/http.sock";
        description = "HTTP Unix socket, accessible only to the instance user and socketGroup.";
      };
      socketGroup = mkOption {
        type = types.str;
        default = unitName name;
        description = "Existing group allowed to connect to the HTTP socket, not private runtime data.";
      };
      workers = mkOption {
        type = types.ints.positive;
        default = 4;
        description = "Number of ASGI worker processes.";
      };
      gracefulShutdownTimeout = mkOption {
        type = types.ints.unsigned;
        default = 25;
        description = "Seconds allowed for ASGI graceful shutdown, before systemd's additional margin.";
      };
      cleanDatabase = {
        enable = lib.mkEnableOption "scheduled SQLite vacuuming for this database";
        onCalendar = mkOption {
          type = types.str;
          default = "weekly";
          description = "systemd calendar for the opt-in cleanup job.";
        };
      };
      staticRoot = mkOption {
        type = types.str;
        readOnly = true;
        default = "${config.packages.assets}/share/oauthclientbridge/static";
        description = "Matching public build-time assets for the host's existing file server.";
      };
      stateDirectory = mkOption {
        type = types.str;
        readOnly = true;
        default = "/var/lib/oauthclientbridge/${name}";
        description = "Private persistent instance data, including sqlite.db.";
      };
      databaseAccessUsers = mkOption {
        type = types.listOf types.str;
        default = [];
        description = ''
          Existing trusted users added to the instance group for SQLite access.
          Enables a setgid state directory and group-writable file creation.
          Use a separate socketGroup for the proxy. Imported databases must already
          have the instance group and mode 0660; backup writers must preserve that
          group and use umask 0007. Does not repair files or configure backups.
        '';
      };
    };
  };
  instanceServices = name: instance: let
    unit = unitName name;
    sharedDatabase = instance.databaseAccessUsers != [];
    # Enforce ownership of writable paths even if the runtime file sets these names.
    environmentScript =
      ''
        export DB_DATABASE=${lib.escapeShellArg "${instance.stateDirectory}/sqlite.db"}
        export PROMETHEUS_MULTIPROC_DIR="$RUNTIME_DIRECTORY/prom"
        export PYTHONDONTWRITEBYTECODE=1
        mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
      ''
      # SQLite creates databases as 0644 before applying the unit's umask.
      # Pre-create only new shared databases; imported files remain operator-owned.
      + lib.optionalString sharedDatabase ''
        if [ ! -e "$DB_DATABASE" ]; then
          (set -o noclobber; : > "$DB_DATABASE")
        fi
      '';
    common = {
      environment = instance.environment;
      serviceConfig =
        {
          User = unit;
          Group = unit;
          LoadCredential = lib.mapAttrsToList (key: path: "${key}:${path}") instance.credentials;
          StateDirectory = "oauthclientbridge/${name}";
          StateDirectoryMode =
            if sharedDatabase
            then "2770"
            else "0700";
          WorkingDirectory = instance.stateDirectory;
          UMask =
            if sharedDatabase
            then "0007"
            else "0077";
          NoNewPrivileges = true;
          PrivateTmp = true;
          PrivateDevices = true;
          ProtectSystem = "strict";
          ProtectHome = true;
          ProtectKernelTunables = true;
          ProtectKernelModules = true;
          ProtectKernelLogs = true;
          ProtectControlGroups = true;
          RestrictSUIDSGID = true;
          RestrictRealtime = true;
          RestrictNamespaces = true;
          LockPersonality = true;
          MemoryDenyWriteExecute = true;
          CapabilityBoundingSet = "";
          RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
          SystemCallFilter = ["@system-service"];
          RuntimeDirectoryMode = "0700";
        }
        // lib.optionalAttrs (instance.environmentFile != null) {
          EnvironmentFile = instance.environmentFile;
        };
    };
    managementUnit = command:
      lib.recursiveUpdate common {
        description = "OAuth Client Bridge ${name}: explicit ${command}";
        # Stop the listener too, so traffic cannot reactivate web during migration.
        conflicts = ["${unit}.service" "${unit}.socket"];
        before = ["${unit}.service" "${unit}.socket"];
        script =
          environmentScript
          + ''
            exec ${instance.packages.management}/bin/oauthclientbridge ${command}
          '';
        serviceConfig = {
          Type = "oneshot";
          RuntimeDirectory = "oauthclientbridge/${name}/private/${command}";
        };
      };
  in
    {
      ${unit} = lib.recursiveUpdate common {
        description = "OAuth Client Bridge (${name})";
        wantedBy = ["multi-user.target"];
        wants = ["network-online.target"];
        requires = ["${unit}.socket"];
        after = ["network-online.target" "${unit}.socket"];
        script =
          environmentScript
          + ''
            # Multiprocess metrics must not retain data from an earlier web process.
            rm -f "$PROMETHEUS_MULTIPROC_DIR"/*.db
            exec ${instance.packages.web}/bin/oauthclientbridge-web \
              --fd 3 \
              --workers ${toString instance.workers} \
              --timeout-graceful-shutdown ${toString instance.gracefulShutdownTimeout}
          '';
        serviceConfig = {
          Type = "simple";
          RuntimeDirectory = "oauthclientbridge/${name}/private/web";
          Sockets = ["${unit}.socket"];
          Restart = "on-failure";
          RestartSec = 5;
          TimeoutStopSec = instance.gracefulShutdownTimeout + 10;
        };
      };
      "${unit}-initdb" = managementUnit "initdb";
      "${unit}-upgradedb" = managementUnit "upgradedb";
    }
    // lib.optionalAttrs instance.cleanDatabase.enable {
      "${unit}-cleandb" = lib.recursiveUpdate common {
        description = "OAuth Client Bridge ${name}: vacuum database";
        script =
          environmentScript
          + ''
            exec ${instance.packages.management}/bin/oauthclientbridge cleandb
          '';
        serviceConfig = {
          Type = "oneshot";
          RuntimeDirectory = "oauthclientbridge/${name}/private/cleandb";
        };
      };
    };
in {
  options.services.oauthclientbridge.instances = mkOption {
    type = types.attrsOf (types.submodule instanceOptions);
    default = {};
    description = "Isolated bridge instances. Each owns its user, SQLite database, and runtime directories.";
  };

  config = lib.mkIf (instances != {}) {
    assertions = lib.concatLists (lib.mapAttrsToList (name: instance: [
        {
          assertion = builtins.match "[a-z][a-z0-9-]{0,11}" name != null;
          message = "OAuth Client Bridge instance names must be 1–12 lowercase letters, digits, or hyphens, starting with a letter.";
        }
        {
          assertion = instance.environmentFile == null || isRuntimeFile instance.environmentFile;
          message = "OAuth Client Bridge environmentFile must be an absolute runtime path outside the Nix store.";
        }
        {
          assertion = lib.all (key: !(builtins.hasAttr key instance.environment)) reserved;
          message = "OAuth Client Bridge owns ${lib.concatStringsSep ", " reserved}.";
        }
        {
          assertion = lib.all (key: lib.elem key credentialNames) (lib.attrNames instance.credentials);
          message = "OAuth Client Bridge credentials must be ${lib.concatStringsSep ", " credentialNames}.";
        }
        {
          assertion = lib.all isRuntimeFile (lib.attrValues instance.credentials);
          message = "OAuth Client Bridge credential files must be absolute runtime paths outside the Nix store.";
        }
        {
          assertion = lib.all (user: builtins.hasAttr user config.users.users) instance.databaseAccessUsers;
          message = "OAuth Client Bridge databaseAccessUsers must name existing users.";
        }
        {
          assertion = builtins.hasAttr instance.socketGroup config.users.groups;
          message = "OAuth Client Bridge socketGroup must name an existing group.";
        }
      ])
      instances);

    users.users =
      lib.mapAttrs' (name: _:
        lib.nameValuePair (unitName name) {
          isSystemUser = true;
          group = unitName name;
        })
      instances;
    users.groups =
      lib.mapAttrs' (name: instance:
        lib.nameValuePair (unitName name) {
          members = instance.databaseAccessUsers;
        })
      instances;
    systemd.tmpfiles.rules = lib.concatLists (lib.mapAttrsToList (name: _: [
        "d /run/oauthclientbridge/${name} 0755 root root -"
        "d /run/oauthclientbridge/${name}/private 0700 ${unitName name} ${unitName name} -"
      ])
      instances);
    systemd.services = lib.foldl' lib.recursiveUpdate {} (lib.mapAttrsToList instanceServices instances);
    systemd.sockets =
      lib.mapAttrs' (name: instance:
        lib.nameValuePair (unitName name) {
          wantedBy = ["sockets.target"];
          requires = ["systemd-tmpfiles-setup.service"];
          after = ["systemd-tmpfiles-setup.service"];
          socketConfig = {
            ListenStream = instance.socketPath;
            SocketUser = unitName name;
            SocketGroup = instance.socketGroup;
            SocketMode = "0660";
            RemoveOnStop = true;
          };
        })
      instances;
    systemd.timers = lib.mapAttrs' (name: instance:
      lib.nameValuePair "${unitName name}-cleandb" {
        wantedBy = ["timers.target"];
        timerConfig = {
          OnCalendar = instance.cleanDatabase.onCalendar;
          Persistent = true;
          RandomizedDelaySec = "15m";
        };
      }) (lib.filterAttrs (_: instance: instance.cleanDatabase.enable) instances);
  };
}
