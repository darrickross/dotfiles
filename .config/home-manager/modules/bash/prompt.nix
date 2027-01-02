# Shell prompt: oh-my-posh when available, minimal color PS1 as fallback.
{ lib, pkgs, ... }:
let
  # Every repo file that affects the generation. A new module or managed file
  # has to be referenced from one of these, so additions are noticed too.
  deployedSource = lib.fileset.toSource {
    root = ../../../..;
    fileset = lib.fileset.unions [
      ../../../../.config
      ../../../../.aws
      ../../../../.claude
      ../../../../.gitconfig
      ../../../../.ssh
      ../../../../.vscode-server
      ../../../../docs/secrets.md
    ];
  };
in
{
  # Checksums of the repo files as of the last 'hms'.
  xdg.stateFile."dotfiles/deployed.sha256".source = pkgs.runCommand "dotfiles-deployed-sha256" { } ''
    cd ${deployedSource}
    find . -type f -print0 | sort -z | xargs -0 sha256sum > $out
  '';

  programs.bash.initExtra = ''
    # Debian-chroot indicator (set by /etc/debian_chroot when inside a chroot).
    if [ -z "''${debian_chroot:-}" ] && [ -r /etc/debian_chroot ]; then
      debian_chroot=$(cat /etc/debian_chroot)
    fi

    # oh-my-posh is installed via home.packages, so the fallback only fires
    # if the home-manager environment is broken or not yet on PATH.
    if oh-my-posh --version >/dev/null 2>&1; then
      eval "$(oh-my-posh init bash --config ~/.config/ohmyposh/bash_prompt.toml)"
    else
      # Fallback: [HH:MM:SS][ExitCode][Hostname]@Username:WorkingDirectory$
      export PS1='[''${debian_chroot:+(''${debian_chroot})}\[\e[32m\]\t\[\e[0m\]][\[\e[91m\]$?\[\e[0m\]]\[\e[35m\]\h\[\e[0m\]@\[\e[36m\]\u\[\e[0m\]:\[\e[33m\]\w\[\e[0m\]\$\[\e[35m\] \[\e[0m\]'
      echo "oh-my-posh not found (it should be installed by home-manager — run 'hms')" >&2
    fi

    # oh-my-posh calls set_poshcontext before rendering each prompt. Flags repo
    # files that differ from what the last 'hms' deployed. Must come after the
    # init above, which defines an empty set_poshcontext of its own.
    _dotfiles_root=$(dotfiles-root 2>/dev/null)
    set_poshcontext() {
      export DOTFILES_STALE=""
      [[ -n "$_dotfiles_root" ]] || return 0
      (builtin cd "$_dotfiles_root" \
        && sha256sum --check --status ~/.local/state/dotfiles/deployed.sha256) 2>/dev/null \
        || DOTFILES_STALE=1
    }
  '';
}
