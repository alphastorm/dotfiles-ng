#!/bin/bash

# Git resolves both a clone's .git directory and a linked worktree's .git file.
# Reject nested directories: rev-parse alone would accept their parent repo.
function is_git_root() {
  local directory=$1 root
  root=$(git -C "$directory" rev-parse --show-toplevel 2>/dev/null) || return 1
  [ "$root" = "$(cd "$directory" && pwd -P)" ]
}

# update.sh sources this helper without running any setup or changing its shell.
if [ "${BASH_SOURCE[0]}" != "$0" ]; then
  return 0
fi

set -euo pipefail

SCRIPTDIR=$(dirname "$0")
cd "$SCRIPTDIR" || exit

# `./setup.sh --check` is the no-effect validation path: it runs the preflight
# below against the machine as it stands -- nothing installed, nothing restowed
# -- and exits.
CHECK_ONLY=
if [ "${1:-}" = --check ]; then
  CHECK_ONLY=1
fi
PRIVATE_DIR=${DOTFILES_PRIVATE_DIR:-"$HOME/.dotfiles-private"}

# detect platform-dependent options
OS=$(uname -s)
echo "os: $OS"

if [ "$OS" == "Darwin" ]; then
  PLATFORM=osx
  PACKAGE_MANAGER=brew

  function load_brew() {
    local brew_executable

    brew_executable=$(command -v brew 2>/dev/null)
    if ! [ -x "$brew_executable" ]; then
      if [ -x /opt/homebrew/bin/brew ]; then
        brew_executable=/opt/homebrew/bin/brew
      elif [ -x /usr/local/bin/brew ]; then
        brew_executable=/usr/local/bin/brew
      else
        return 1
      fi
    fi

    eval "$("$brew_executable" shellenv)"
    # shellenv prints nothing when PATH already starts with Homebrew's bin and
    # sbin, as in a login shell that read only ~/.zprofile, so it can leave the
    # prefix unset.
    HOMEBREW_PREFIX=${HOMEBREW_PREFIX:-$("$brew_executable" --prefix)}
    export HOMEBREW_PREFIX
  }

  # A check installs nothing and validates the supplied PATH, without shellenv
  # silently adding Stow from a Homebrew installation outside that PATH.
  if [ -z "$CHECK_ONLY" ] && ! load_brew; then
    HOMEBREW_INSTALLER=$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh) || {
      echo "error: failed to download the Homebrew installer." >&2
      exit 1
    }
    /bin/bash -c "$HOMEBREW_INSTALLER" || {
      echo "error: the Homebrew installer failed." >&2
      exit 1
    }
    unset HOMEBREW_INSTALLER

    if ! load_brew; then
      echo "error: Homebrew is unavailable after installation." >&2
      exit 1
    fi
  fi
elif [ "$OS" == "Linux" ]; then
  PLATFORM=linux
  if [ "$(command -v apt-get)" ]; then
    PACKAGE_MANAGER=apt
  else
    echo 'no package manager found.  install aptitude to continue.'
    exit 1
  fi
else
  echo "unrecognized os: $OS"
  exit 1
fi
echo "platform: $PLATFORM"
echo "package manager: $PACKAGE_MANAGER"

function install_brew_packages() {
  echo "installing homebrew packages..."
  # Install, never upgrade: a formula already present stays at its version. A
  # Homebrew shared with other accounts must not have their toolchains moved by
  # this script.
  local -x HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_UPGRADE=1
  brew install \
    bat \
    cmake \
    coreutils \
    csshx \
    git-lfs \
    gpg \
    htop \
    httpie \
    hugo \
    jq \
    just \
    lsd \
    mise \
    node \
    pinentry \
    pinentry-mac \
    pngquant \
    pnpm \
    python-setuptools \
    python@3.13 \
    ripgrep \
    semgrep \
    shellcheck \
    stow \
    tree \
    uv \
    vim \
    wget \
    zsh

  # OMP's plugin manager runs `bun` from PATH, as does install_omp_plugins. A
  # host that already has a bun keeps the one it has.
  command -v bun >/dev/null 2>&1 || brew install bun

  # Upstream OMP from its author's tap, pinned: a routine `brew upgrade` skips
  # it, and scripts/upgrade-omp.sh upgrades, verifies and re-pins it.
  brew install can1357/tap/omp
  brew pin can1357/tap/omp

  brew install --cask codex
  # A font and a desktop app serve a GUI login. Over SSH on a headless host
  # there is none, and keybase's postflight would install its helper anyway.
  # A Keybase.app installed outside Homebrew already serves; installing the cask
  # over it fails, and adopting it needs sudo.
  if [ "$(launchctl managername 2>/dev/null)" = Aqua ]; then
    brew install --cask font-meslo-lg-nerd-font
    [ -d /Applications/Keybase.app ] || brew install --cask keybase
    # The IRC client is for the laptop only.
    if [[ "$(pmset -g batt)" == *InternalBattery* ]]; then
      brew install --cask textual
    fi
  else
    echo "note: skipping desktop casks font-meslo-lg-nerd-font, keybase and textual outside a GUI session" >&2
  fi

  # Language servers omp/.omp/agent/lsp.json launches, several by their
  # /opt/homebrew/bin path. OMP runs typescript-language-server for projects
  # pinned below TypeScript 7 and `tsc --lsp` for the rest; luau runs
  # tern-sidepulse's headless checks beside install_luau_lsp's server; ty is the
  # Python type checker. A repository still gated by Pyright re-enables the
  # pyright entry in its .omp/lsp.json and runs it from its own environment.
  brew install \
    bash-language-server \
    cmake-language-server \
    dockerfile-language-server \
    gopls \
    helm-ls \
    just-lsp \
    luau \
    marksman \
    ruby-lsp \
    ruff \
    ty \
    typescript \
    typescript-language-server \
    vscode-langservers-extracted \
    yaml-language-server
}

function install_apt_packages() {
  echo "installing APT packages..."
  sudo apt-get update

  sudo apt-get install -y \
    bat \
    bsdextrautils \
    build-essential \
    cmake \
    curl \
    gawk \
    git \
    git-lfs \
    gnupg \
    jq \
    lsd \
    nodejs \
    npm \
    openssh-client \
    python3-dev \
    python3-pip \
    ripgrep \
    screen \
    shellcheck \
    stow \
    tree \
    unzip \
    vim \
    zsh

  # Debian installs bat as batcat to avoid a package-name collision.
  if ! command -v bat >/dev/null 2>&1 &&
     command -v batcat >/dev/null 2>&1; then
    mkdir -p "$HOME/.local/bin"
    ln -sfn "$(command -v batcat)" "$HOME/.local/bin/bat"
    export PATH="$HOME/.local/bin:$PATH"
  fi

  if ! command -v bat >/dev/null 2>&1; then
    echo "error: the bat package did not provide bat or batcat." >&2
    return 1
  fi
}

function install_login_shell() {
  local user zsh_path current_shell passwd_entry

  user=$(whoami)
  if [ "$PLATFORM" == osx ]; then
    current_shell=$(dscl . -read "/Users/$user" UserShell)
    current_shell=${current_shell#UserShell: }
  else
    passwd_entry=$(getent passwd "$user") || {
      echo "error: unable to read the login shell for $user." >&2
      return 1
    }
    IFS=: read -r _ _ _ _ _ _ current_shell <<< "$passwd_entry"
  fi
  # Any zsh the system lists is a login shell this configuration supports, so a
  # host already on /bin/zsh keeps it rather than needing sudo to switch builds.
  if [ "${current_shell##*/}" = zsh ] && [ -x "$current_shell" ] && grep -Fxq "$current_shell" /etc/shells; then
    return 0
  fi

  zsh_path=$(command -v zsh)
  if [ -z "$zsh_path" ] || ! [ -x "$zsh_path" ]; then
    echo "error: zsh is unavailable after package installation." >&2
    return 1
  fi
  if ! grep -Fxq "$zsh_path" /etc/shells; then
    printf '%s\n' "$zsh_path" | sudo tee -a /etc/shells >/dev/null
  fi
  sudo chsh -s "$zsh_path" "$user"
}

function install_common_settings() {
  echo "installing common settings..."
  stow -R -t "$HOME" stow


  # install the solarized dark theme for bat once
  local bat_config_dir theme_file
  bat_config_dir=$(bat --config-dir)
  theme_file="${bat_config_dir}/themes/Solarized (dark).tmTheme"
  if ! [ -r "$theme_file" ]; then
    (
      mkdir -p "${bat_config_dir}/themes"
      cd "${bat_config_dir}/themes"
      curl -fL --proto '=https' --proto-redir '=https' \
        "https://raw.githubusercontent.com/braver/Solarized/87e01090cf5fb821a234265b3138426ae84900e7/Solarized%20(dark).tmTheme" \
        -o "Solarized (dark).tmTheme"
      bat cache --build
    )
  fi
}

# Directories that hold private keys. A package may ship config files for one
# (@mac/.gnupg holds gpg.conf and gpg-agent.conf), but stow folds a directory
# that only one package owns into a single link, and a folded key directory
# keeps every key it gains inside the checkout: ignored by git, yet copied by
# any rsync or backup of the checkout. Each must be a real directory that stow
# fills with per-file links.
KEY_DIRS=(.gnupg .ssh)

# Fails, naming each offender, when a key directory resolves into either
# checkout, or a checkout's copy of one holds anything git does not track.
function check_key_dirs() {
  local checkout real dir stray failed=0
  for checkout in "$PWD" "$PRIVATE_DIR"; do
    is_git_root "$checkout" || continue
    real=$(cd "$checkout" && pwd -P)
    for dir in "${KEY_DIRS[@]}"; do
      if [ -L "$HOME/$dir" ] && [[ "$(cd "$HOME/$dir" && pwd -P)/" == "$real/"* ]]; then
        echo "error: ~/$dir links into $checkout, so the keys it gains are stored there" >&2
        failed=1
      fi
      # Even a read-only ls-files can write fsmonitor daemon cookies or invoke
      # a configured hook. Walk the checkout directly during this inspection.
      stray=$(git -c core.fsmonitor=false -C "$checkout" ls-files --others -- "*/$dir/*")
      if [ -n "$stray" ]; then
        printf 'error: untracked files in a key directory of %s:\n%s\n' "$checkout" "$stray" >&2
        failed=1
      fi
    done
  done
  if [ "$failed" = 1 ]; then
    echo "./setup.sh moves GnuPG's state into a real ~/.gnupg; move anything else by hand" >&2
    return 1
  fi
}

# Report the required global LFS filter without changing Git configuration.
function check_git_lfs() {
  if command -v git-lfs >/dev/null 2>&1; then
    return 0
  fi
  if [ "$(git config --global --type=bool --get filter.lfs.required)" = true ]; then
    echo "error: git-lfs is not on PATH but the global filter.lfs.required is true" >&2
    return 1
  fi
  echo "note: git-lfs is not on PATH; no required global LFS filter is configured" >&2
  return 0
}

# Turns a ~/.gnupg folded into @mac back into a real directory. It runs before
# `stow -D @mac`, which would drop the fold's link and leave gpgconf unable to
# reach the agent whose sockets sit in the fold.
function ensure_gnupg_home() {
  local package=@mac/.gnupg entry name
  if [ -L "$HOME/.gnupg" ] && [ "$(cd "$HOME/.gnupg" && pwd -P)" = "$(cd "$package" && pwd -P)" ]; then
    if command -v gpgconf >/dev/null; then
      gpgconf --kill all
    fi
    rm "$HOME/.gnupg"
  fi
  mkdir -p "$HOME/.gnupg"
  chmod 700 "$HOME/.gnupg"
  # Everything in the package that git does not track is GnuPG's own state.
  while IFS= read -r entry; do
    name=${entry##*/}
    if git ls-files --error-unmatch -- "$package/$name" >/dev/null 2>&1; then
      continue
    fi
    case $name in
      S.* | .#lk*) rm -f "$entry" ;; # the stopped agent's sockets, stale lock files
      *)
        if [ -e "$HOME/.gnupg/$name" ]; then
          echo "error: both $entry and ~/.gnupg/$name exist; merge them by hand" >&2
          return 1
        fi
        mv "$entry" "$HOME/.gnupg/"
        ;;
    esac
  done < <(find "$package" -mindepth 1 -maxdepth 1)
}

function install_osx_settings() {
  echo "installing osx settings..."
  ensure_gnupg_home
  stow -D -t "$HOME" @mac
  mkdir -p "$HOME/.zsh"
  stow -S -t "$HOME" @mac
  defaults write com.apple.Dock autohide -bool TRUE
  defaults write com.apple.Finder AppleShowAllFiles -bool TRUE
  # disable natural scrolling
  defaults write -g com.apple.swipescrolldirection -bool FALSE
  # fastest key repeat rates
  defaults write -g InitialKeyRepeat -int 15 # 225 ms
  defaults write -g KeyRepeat -int 2 # 30 ms
  defaults write -g com.apple.trackpad.scaling 1
  # disable mouse acceleration
  defaults write .GlobalPreferences com.apple.mouse.scaling -1
  # enable dark mode; System Events exists only inside a GUI login, which an
  # SSH session on a host nobody is logged in to graphically lacks
  osascript -e 'tell application "System Events" to tell appearance preferences to set dark mode to true' ||
    echo "note: dark mode not set: no GUI session reachable from here" >&2
}

function install_linux_settings() {
  echo "installing linux settings..."
  stow -R -t "$HOME" @linux
}

# rustup's own installer, which keeps toolchains under ~/.cargo and ~/.rustup.
# zsh/.zshenv already puts ~/.cargo/bin on PATH, so it leaves profiles alone.
function install_rustup() {
  export PATH="$HOME/.cargo/bin:$PATH"
  if command -v rustup >/dev/null 2>&1; then
    return 0
  fi
  echo "installing rustup..."
  local installer
  installer=$(curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs) || {
    echo "error: failed to download the rustup installer." >&2
    return 1
  }
  sh -c "$installer" rustup-init -y --no-modify-path
}

# rust-analyzer is a rustup component. lspmux shares one rust-analyzer per
# workspace across OMP sessions and editors: OMP wraps rust-analyzer in
# `lspmux client` whenever `lspmux status` answers, and spawns it directly
# otherwise. Both need a Rust toolchain, so without rustup this step is skipped.
LSPMUX_GIT=https://codeberg.org/p2502/lspmux.git
LSPMUX_REV=18861f9d59e74ece8d867772cf07fa302c2dae98
LSPMUX_LABEL=org.codeberg.p2502.lspmux

function install_language_tooling() {
  if ! command -v rustup >/dev/null 2>&1; then
    echo "note: rustup not found; skipping rust-analyzer and lspmux" >&2
    return 0
  fi
  echo "installing rust-analyzer and lspmux..."
  rustup component add rust-analyzer rust-src
  if ! [ -x "$HOME/.local/bin/lspmux" ]; then
    cargo install --locked --root "$HOME/.local" --git "$LSPMUX_GIT" --rev "$LSPMUX_REV" lspmux
  fi
  if [ "$PLATFORM" = osx ]; then
    install_lspmux_agent
  fi
}

# luau-lsp has no Homebrew formula; this is the release tern-sidepulse pins.
LUAU_LSP_VERSION=1.70.1
LUAU_LSP_MACOS_SHA256=7d3936e8dec6dc77547abd061d2e950da392562a5f94858b880f23dba50d84cd

function install_luau_lsp() {
  if [ "$("$HOME/.local/bin/luau-lsp" --version 2>/dev/null)" = "$LUAU_LSP_VERSION" ]; then
    return 0
  fi
  echo "installing pinned luau-lsp $LUAU_LSP_VERSION..."
  mkdir -p "$HOME/.local/bin"
  (
    local cleanup_command workdir
    workdir=$(mktemp -d)
    printf -v cleanup_command 'rm -rf %q' "$workdir"
    # shellcheck disable=SC2064
    trap "$cleanup_command" EXIT
    curl -fsSL --proto '=https' --proto-redir '=https' \
      "https://github.com/JohnnyMorganz/luau-lsp/releases/download/$LUAU_LSP_VERSION/luau-lsp-macos.zip" \
      -o "$workdir/luau-lsp.zip"
    if ! _verify_sha256 "$LUAU_LSP_MACOS_SHA256" "$workdir/luau-lsp.zip"; then
      echo "error: luau-lsp checksum verification failed." >&2
      exit 1
    fi
    unzip -q "$workdir/luau-lsp.zip" luau-lsp -d "$workdir"
    install -m 0755 "$workdir/luau-lsp" "$HOME/.local/bin/luau-lsp"
  )
}

# PowerShell Editor Services has no Homebrew formula either. omp/.omp/agent/lsp.json
# starts it under pwsh for PowerShell scripts. This script installs no pwsh, so
# a host without one skips the server, and OMP finds none to start there.
PSES_VERSION=4.7.0
PSES_SHA256=5084f0326cc88539e9d880b08f6c52ce5be4672bb8ecee8921e35f8895a6b9d7
PSES_DIR="$HOME/.local/share/powershell-editor-services"

function install_powershell_editor_services() {
  if ! command -v pwsh >/dev/null 2>&1; then
    echo "note: pwsh not found; skipping PowerShell Editor Services" >&2
    return 0
  fi
  if grep -qs "^ModuleVersion = '$PSES_VERSION'" "$PSES_DIR/PowerShellEditorServices/PowerShellEditorServices.psd1"; then
    return 0
  fi
  echo "installing pinned PowerShell Editor Services $PSES_VERSION..."
  mkdir -p "$(dirname "$PSES_DIR")"
  (
    local cleanup_command workdir
    workdir=$(mktemp -d)
    printf -v cleanup_command 'rm -rf %q' "$workdir"
    # shellcheck disable=SC2064
    trap "$cleanup_command" EXIT
    curl -fsSL --proto '=https' --proto-redir '=https' \
      "https://github.com/PowerShell/PowerShellEditorServices/releases/download/v$PSES_VERSION/PowerShellEditorServices.zip" \
      -o "$workdir/PowerShellEditorServices.zip"
    if ! _verify_sha256 "$PSES_SHA256" "$workdir/PowerShellEditorServices.zip"; then
      echo "error: PowerShell Editor Services checksum verification failed." >&2
      exit 1
    fi
    unzip -q "$workdir/PowerShellEditorServices.zip" -d "$workdir/bundle"
    # The bundle replaces an older one whole: its modules are loaded by path.
    rm -rf "$PSES_DIR"
    mv "$workdir/bundle" "$PSES_DIR"
  )
}

# The agent is linked only once the binary exists: launchd loads every plist in
# LaunchAgents at login and would restart a missing server every ten seconds.
function install_lspmux_agent() {
  local source="$PWD/launchd/$LSPMUX_LABEL.plist"
  local target="$HOME/Library/LaunchAgents/$LSPMUX_LABEL.plist"
  local domain
  domain="gui/$(id -u)"

  # config.toml (@mac) listens in ~/Library/Caches/lspmux, and lspmux does not
  # create that directory: without it the server exits 1 every ten seconds.
  mkdir -p "$HOME/Library/Caches/lspmux"
  if ! [ -L "$target" ] || [ "$(readlink "$target")" != "$source" ]; then
    if [ -e "$target" ] || [ -L "$target" ]; then
      echo "error: refusing to replace $target; remove it and rerun" >&2
      return 1
    fi
    mkdir -p "$HOME/Library/LaunchAgents"
    ln -s "$source" "$target"
  fi
  if ! launchctl print "$domain" >/dev/null 2>&1; then
    # No GUI login (an SSH session): launchd loads the link at the next one.
    echo "note: no $domain session; lspmux starts at the next GUI login" >&2
  elif ! launchctl print "$domain/$LSPMUX_LABEL" >/dev/null 2>&1; then
    launchctl bootstrap "$domain" "$target"
  fi
}

function _verify_sha256() {
  local expected file
  expected=$1
  file=$2

  if command -v shasum >/dev/null 2>&1; then
    printf '%s  %s\n' "$expected" "$file" |
      shasum -a 256 --check >/dev/null 2>&1
  elif command -v sha256sum >/dev/null 2>&1; then
    printf '%s  %s\n' "$expected" "$file" |
      sha256sum -c >/dev/null 2>&1
  else
    echo "error: sha256sum or shasum is required to verify downloads." >&2
    return 1
  fi
}

function _migrate_vim_plugin_remote() {
  local current_url directory expected_url
  directory=$1
  expected_url=$2

  if ! is_git_root "$directory"; then
    return 0
  fi
  if ! current_url=$(git -C "$directory" remote get-url origin); then
    echo "error: $directory has no origin remote." >&2
    return 1
  fi
  if [ "$current_url" != "$expected_url" ]; then
    git -C "$directory" remote set-url origin "$expected_url"
  fi
}


function install_vim_plug() {
  local commit destination expected_sha256 url
  commit=88e31471818e9a29a8a20a0ee61360cfd7bdc1cd
  expected_sha256=7e2b20cd909da9c456498684c98f03c63829170f01e34595dd8e1818a217d37c
  destination="$HOME/.vim/autoload/plug.vim"
  url="https://raw.githubusercontent.com/junegunn/vim-plug/$commit/plug.vim"

  if ! _verify_sha256 "$expected_sha256" "$destination"; then
    echo "installing pinned vim-plug..."
    mkdir -p "$HOME/.vim/autoload"
    (
      local cleanup_command temporary_file
      temporary_file=$(mktemp "$destination.tmp.XXXXXX")
      printf -v cleanup_command 'rm -f %q' "$temporary_file"
      # Capture the path before local scope exits.
      # shellcheck disable=SC2064
      trap "$cleanup_command" EXIT
      curl -fsSL --proto '=https' --proto-redir '=https' \
        "$url" -o "$temporary_file"
      if ! _verify_sha256 "$expected_sha256" "$temporary_file"; then
        echo "error: vim-plug checksum verification failed." >&2
        exit 1
      fi
      chmod 0644 "$temporary_file"
      mv -f "$temporary_file" "$destination"
      trap - EXIT
    )
  fi

  _migrate_vim_plugin_remote "$HOME/.vim/plugged/ale" \
    https://github.com/dense-analysis/ale.git
  _migrate_vim_plugin_remote "$HOME/.vim/plugged/nerdcommenter" \
    https://github.com/preservim/nerdcommenter.git
  _migrate_vim_plugin_remote "$HOME/.vim/plugged/nerdtree" \
    https://github.com/preservim/nerdtree.git
  _migrate_vim_plugin_remote "$HOME/.vim/plugged/indentline" \
    https://github.com/preservim/vim-indentline.git
  _migrate_vim_plugin_remote "$HOME/.vim/plugged/youcompleteme" \
    https://github.com/ycm-core/YouCompleteMe.git

  echo "installing missing Vim plugins..."
  vim '+PlugInstall --sync' +qa!
}

function install_zplug() {
  local cleanup_command commit expected_sha256 installer url
  if [ -r "$HOME/.zplug/init.zsh" ]; then
    return 0
  fi

  if [ -e "$HOME/.zplug" ]; then
    echo "error: $HOME/.zplug exists but is incomplete; remove or repair it before rerunning setup." >&2
    return 1
  fi

  commit=408816a046d034f168efdf452acf2a4b544ad1bb
  expected_sha256=5217cccd6ff5e7d085aa266e69ae9ca61ae54f582ca0f0d8a6069c63ecbf3592
  url="https://raw.githubusercontent.com/zplug/installer/$commit/installer.zsh"
  (
    installer=$(mktemp "${TMPDIR:-/tmp}/zplug-installer.XXXXXX")
    printf -v cleanup_command 'rm -f %q' "$installer"
    # Capture the path before local scope exits.
    # shellcheck disable=SC2064
    trap "$cleanup_command" EXIT

    curl -fsSL --proto '=https' --proto-redir '=https' \
      "$url" -o "$installer"
    if ! _verify_sha256 "$expected_sha256" "$installer"; then
      echo "error: zplug installer checksum verification failed." >&2
      exit 1
    fi
    zsh "$installer"
    trap - EXIT
    rm -f "$installer"
  )
}

function install_zplug_plugins() {
  if ! [ -r "$HOME/.zplugrc" ]; then
    echo "error: $HOME/.zplugrc is unavailable after stowing dotfiles." >&2
    return 1
  fi

  echo "installing missing Zsh plugins..."
  ZPLUG_LOADFILE="$HOME/.zplugrc" zsh -c '
    source "$HOME/.zplug/init.zsh"
    zplug check || zplug install
  '
}

function stow_dotfiles() {
  echo "stowing dotfiles from $SCRIPTDIR to $HOME..."
  stow -R -t "$HOME" git
  stow -R -t "$HOME" vim
  stow -R -t "$HOME" zsh

  stow -D -t "$HOME" omp
  # Pre-create every directory that something OTHER than a single stow package
  # writes into. Stow folds a directory into one symlink when exactly one package
  # owns it, and a folded directory then belongs to that package's repository --
  # so anything else writing there writes into the repository.
  #
  # Two kinds qualify:
  #   - shared between packages: `critical-review` takes the skill and the LRHE
  #     harness from public, the corpus and answer key from private.
  #   - written by the OMP runtime: `profiles/audit/agent` holds agent.db,
  #     history.db, models.db and their WAL files. Fold it and OMP writes live
  #     databases into .dotfiles-private on every run.
  #
  # `agent/agents` is deliberately NOT here. Nothing but agent definitions lives
  # in it and only the private package owns them, so letting it fold makes the
  # whole directory one symlink into the repository. That is what stops
  # `omp agents unpack --user` from re-breaking stow: an unpacked file lands in
  # the private checkout as a visible, revertible diff instead of as a foreign
  # real file that stow refuses to overwrite and aborts the whole package on.
  #
  # `agent/managed-skills` and `plugins` are in neither group: no stow layout can
  # own a directory whose writer refuses links or renames files over them. They
  # are runtime worktrees -- see ensure_runtime_worktree.
  mkdir -p \
    "$HOME/.omp" \
    "$HOME/.omp/agent" \
    "$HOME/.omp/agent/extensions" \
    "$HOME/.omp/agent/skills" \
    "$HOME/.omp/agent/skills/critical-review" \
    "$HOME/.omp/profiles/audit/agent" \
    "$HOME/.gemini" \
    "$HOME/.gemini/antigravity-cli" \
    "$HOME/.gemini/antigravity-cli/themes" \
    "$HOME/.gemini/config" \
    "$HOME/.gemini/config/agents" \
    "$HOME/.gemini/config/rules" \
    "$HOME/.gemini/config/plugins" \
    "$HOME/.gemini/config/skills"
  stow -S -t "$HOME" omp
}

# Directories an OMP runtime writer owns, one "<branch> <path>" line each. Each
# is a git worktree of the private repository on its own branch, never a stow
# target: stow can only offer links, and these writers refuse or replace them.
#   - `manage_skill` and `learn` refuse a symlinked managed-skills root, skill
#     directory, or SKILL.md, so the fold that once tracked the skills failed
#     every write.
#   - `omp plugin install` runs bun in ~/.omp/plugins, and bun saves bun.lock by
#     renaming a temp file over it. The stowed link became a real file, and the
#     next `stow -R omp-private` aborted the whole package on it.
# In a worktree the runtime writes real files, and every change it makes is
# still a visible, revertible, pushable diff: `git -C <path> status`.
function runtime_worktrees() {
  printf '%s %s\n' \
    omp-managed-skills "$HOME/.omp/agent/managed-skills" \
    omp-plugins "$HOME/.omp/plugins"
}

function is_runtime_worktree() {
  local branch=$1 target=$2
  is_git_root "$target" &&
    [ "$(git -C "$target" rev-parse --path-format=absolute --git-common-dir)" = \
      "$(git -C "$PRIVATE_DIR" rev-parse --path-format=absolute --git-common-dir)" ] &&
    [ "$(git -C "$target" branch --show-current 2>/dev/null)" = "$branch" ]
}

function ensure_runtime_worktree() {
  local branch=$1 target=$2

  # A symlink here is a stow fold from the old layout. `stow -R` leaves it
  # behind dangling, and a link holds no data.
  if [ -L "$target" ]; then
    rm "$target"
  fi
  if [ ! -e "$target" ]; then
    # A deleted worktree stays registered, and `worktree add` refuses a
    # registered path until the registration is pruned.
    git -C "$PRIVATE_DIR" worktree prune
    git -C "$PRIVATE_DIR" worktree add "$target" "$branch"
  fi
  if ! is_runtime_worktree "$branch" "$target"; then
    echo "error: $target must be a git worktree of $PRIVATE_DIR on branch $branch" >&2
    return 1
  fi
  if [ -n "$(git -C "$target" status --porcelain)" ]; then
    echo "note: uncommitted changes in $target" >&2
  fi
}

# Every package this script stows, one "<package> <stow directory>" line each,
# in the order the steps below restow them. preflight_stow simulates exactly
# this list, so a package added to those steps belongs here too.
function stow_packages() {
  local platform_package=@mac
  [ "$PLATFORM" = osx ] || platform_package=@linux
  printf '%s %s\n' stow "$PWD" "$platform_package" "$PWD" git "$PWD" vim "$PWD" zsh "$PWD" omp "$PWD"
  if is_git_root "$PRIVATE_DIR"; then
    printf '%s %s\n' omp-private "$PRIVATE_DIR"
    if [ "$OS" == "Darwin" ]; then
      printf '%s %s\n' zsh-private "$PRIVATE_DIR"
    fi
  fi
}

# Simulate every restow before anything changes. Stow aborts a whole package on
# its first conflict -- a real file where one of its links belongs, which is what
# a runtime saving by rename leaves behind -- and `set -e` then stopped this
# script at that package, with everything before it applied and everything after
# it skipped. Now it stops up front and names every conflict at once.
function preflight_stow() {
  local failed=0 package dir output branch target
  STOW_SIMULATED=0
  if ! command -v stow >/dev/null; then
    if [ -n "$CHECK_ONLY" ]; then
      echo "error: stow is not installed; package restow was not simulated" >&2
      return 1
    fi
    return 0 # first run: stow arrives with the packages, and nothing is stowed yet
  fi
  while read -r package dir; do
    [ -d "$dir/$package" ] || continue
    STOW_SIMULATED=$((STOW_SIMULATED + 1))
    if ! output=$(stow --simulate --restow --dir "$dir" --target "$HOME" "$package" 2>&1); then
      printf 'conflict: %s\n%s\n' "$package" "$output" >&2
      failed=1
    fi
  done <<EOF
$(stow_packages)
EOF
  if is_git_root "$PRIVATE_DIR"; then
    while read -r branch target; do
      if [ -e "$target" ] && [ ! -L "$target" ] && ! is_runtime_worktree "$branch" "$target"; then
        echo "conflict: $target must be a git worktree of $PRIVATE_DIR on branch $branch" >&2
        failed=1
      fi
    done <<EOF
$(runtime_worktrees)
EOF
  fi
  if [ "$failed" -ne 0 ]; then
    echo "error: nothing was changed; resolve the conflicts above, then rerun" >&2
    return 1
  fi
}

function stow_private_dotfiles() {
  local private_dir=$PRIVATE_DIR branch target

  if [ -e "$private_dir" ] || [ -L "$private_dir" ]; then
    if ! is_git_root "$private_dir"; then
      echo "error: private dotfiles path is not a Git repository root: $private_dir" >&2
      return 1
    fi
  elif ! git clone git@github.com:alphastorm/dotfiles-private.git "$private_dir"; then
    echo "warning: private dotfiles unavailable; continuing with public configuration." >&2
    return 0
  else
    if [ ! -e "$(git -C "$private_dir" rev-parse --path-format=absolute --git-path hooks)/pre-push" ]; then
      git -C "$private_dir" lfs install --local
    fi
  fi

  # Before stow, not after: the global ignore keeps stow off these paths either
  # way, and an unrelated package conflict must not strand a stale fold.
  while read -r branch target; do
    ensure_runtime_worktree "$branch" "$target" </dev/null
  done <<EOF
$(runtime_worktrees)
EOF

  # -R, not -S. A plain -S leaves stale links behind when a file moves between the
  # public and private packages: the old package's link survives, the new package
  # refuses to overwrite something it does not own, and stow then aborts the whole
  # operation. That is exactly how five agent definitions ended up unstowable, three
  # of them dangling and silently not loading. The public package above already
  # unstows first; do the same here so a rerun repairs rather than jams.
  # Skill installers write into ~/.agents too, and this package ships only its
  # rules, so the directory itself stays real (see the pre-create list above).
  mkdir -p \
    "$HOME/.agents" \
    "$HOME/.gemini" \
    "$HOME/.gemini/config" \
    "$HOME/.gemini/config/agents" \
    "$HOME/.gemini/config/rules" \
    "$HOME/.gemini/config/plugins" \
    "$HOME/.gemini/config/skills"
  stow -R -d "$private_dir" -t "$HOME" omp-private
  # Extensions and Antigravity plugins are executable configuration. Keep their
  # source packages unwritable by group/other users: stowed entries inherit checkout modes.
  if [ -d "$private_dir/omp-private/.omp/agent/extensions" ]; then
    chmod -R go-w "$private_dir/omp-private/.omp/agent/extensions"
  fi
  if [ -d "$private_dir/omp-private/.gemini/config/plugins" ]; then
    chmod -R go-w "$private_dir/omp-private/.gemini/config/plugins"
  fi
  if [ "$OS" == "Darwin" ]; then
    stow -R -d "$private_dir" -t "$HOME" zsh-private
  fi
  # This public checkout's pre-push hook lives in the private one, beside the
  # list of private names it keeps out of public commits: published, that list
  # would itself leak what it protects.
  if [ -x "$private_dir/hooks/public-pre-push" ]; then
    ln -sfn "$private_dir/hooks/public-pre-push" "$(git rev-parse --git-path hooks)/pre-push"
  fi
}

# Typecheck dependencies are local to each checkout, not stowed into HOME.
function install_typecheck_tooling() {
  if ! command -v bun >/dev/null 2>&1; then
    echo "note: bun not found; skipping the dotfiles typecheck tooling" >&2
    return 0
  fi
  echo "installing dotfiles typecheck tooling..."
  bun install --frozen-lockfile
  if is_git_root "$PRIVATE_DIR" && [ -f "$PRIVATE_DIR/package.json" ]; then
    (cd "$PRIVATE_DIR" && bun install --frozen-lockfile)
  fi
}

# Tracked plugin files must converge before installing their frozen dependencies.
function sync_omp_runtime_worktrees() {
  bun omp/.omp/agent/extensions/stow-health.ts --sync-runtime-worktrees
}

# The omp-plugins worktree records package.json and bun.lock; node_modules is
# each host's own, and nothing here built it. Install dependencies locally so
# stock OMP can load the configured plugins on a new host.
function install_omp_plugins() {
  local plugins_dir=$HOME/.omp/plugins
  [ -f "$plugins_dir/package.json" ] || return 0 # no private repository
  if ! command -v bun >/dev/null 2>&1; then
    echo "note: bun not found; skipping the OMP plugins in $plugins_dir" >&2
    return 0
  fi
  echo "installing OMP plugins..."
  # Frozen: exactly what the branch records. A bun.lock rewritten here would be
  # committed and pushed to every host by runtime convergence.
  (cd "$plugins_dir" && bun install --frozen-lockfile)
}

# The critical-review resolver and the LRHE harness run from lrhe/.venv, the
# interpreter the review policy pins. requirements.txt is the recipe.
function install_lrhe_venv() {
  local lrhe="$PWD/omp/.omp/agent/skills/critical-review/lrhe"

  if ! command -v uv >/dev/null 2>&1; then
    echo "note: uv not found; skipping the critical-review harness venv" >&2
    return 0
  fi
  echo "installing the critical-review harness venv..."
  # --clear replaces a venv whose interpreter is gone.
  [ -x "$lrhe/.venv/bin/python" ] || uv venv --clear --python 3.13 "$lrhe/.venv"
  uv pip install --python "$lrhe/.venv/bin/python" -r "$lrhe/requirements.txt"
}

# OMP's eval py cells run in ~/.omp/python-env because the private config pins
# python.interpreter there, so OMP never falls back to PATH when it is set.
function install_omp_python_env() {
  local env="$HOME/.omp/python-env"

  if ! command -v uv >/dev/null 2>&1; then
    echo "note: uv not found; skipping the OMP eval Python env" >&2
    return 0
  fi
  echo "installing the OMP eval Python env..."
  [ -x "$env/bin/python" ] || uv venv --clear --python 3.14 "$env"
  uv pip install --python "$env/bin/python" brotli jsonschema orjson pillow PyYAML websockets zstandard
}

# run main installation
echo "dotfiles path: $SCRIPTDIR"

function report_check_root() {
  local label=$1 directory=$2 root commit branch
  if ! is_git_root "$directory"; then
    if [ "$label" = private ] && [ ! -e "$directory" ] && [ ! -L "$directory" ]; then
      echo "private: skipped (path does not exist: $directory)"
      return 0
    fi
    echo "$label: skipped (not a Git repository root: $directory)"
    echo "error: $label dotfiles path is not a Git repository root: $directory" >&2
    return 1
  fi
  root=$(git -C "$directory" rev-parse --show-toplevel)
  commit=$(git -C "$directory" rev-parse --short HEAD) || return 1
  branch=$(git -C "$directory" branch --show-current)
  printf '%s: %s @ %s (%s)\n' "$label" "$root" "$commit" "${branch:-detached}"
}

if [ -n "$CHECK_ONLY" ]; then
  check_failed=0
  report_check_root public "$PWD" || check_failed=1
  report_check_root private "$PRIVATE_DIR" || check_failed=1
  preflight_stow || check_failed=1
  check_key_dirs || check_failed=1
  check_git_lfs || check_failed=1
  if [ "$check_failed" -ne 0 ]; then
    exit 1
  fi
  echo "check passed: $STOW_SIMULATED package restows simulated without conflicts; key directories and LFS requirements checked"
  exit 0
fi

# Before anything changes: an install that cannot be restowed stops here with
# every conflict listed, instead of partway through.
preflight_stow
"install_${PACKAGE_MANAGER}_packages"
if ! command -v git-lfs >/dev/null 2>&1; then
  echo "error: git-lfs is required by the LFS filter declared in git/.gitconfig" >&2
  exit 1
fi

install_login_shell


install_common_settings
"install_${PLATFORM}_settings"
if [ "$PLATFORM" = osx ]; then
  install_rustup
  install_luau_lsp
fi
install_language_tooling
install_powershell_editor_services
stow_dotfiles
stow_private_dotfiles
install_typecheck_tooling
sync_omp_runtime_worktrees
install_omp_plugins
check_key_dirs
install_lrhe_venv
install_omp_python_env
install_zplug
install_zplug_plugins
install_vim_plug

echo "done!"
