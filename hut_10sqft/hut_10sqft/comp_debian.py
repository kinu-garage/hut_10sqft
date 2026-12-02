#! /usr/bin/env python3

# Licensed under Apache 2
# Copyright (C) 2025 Kinu Garage

import argparse
import os
import pwd
import re
import shlex
import stat
import subprocess

from hut_10sqft.host_config import HostConf
from hut_10sqft.config_dispatch import ConfigDispatch
from hut_10sqft.abst_comp_setup import ShellCapableOsSetup
from hut_10sqft_lib.os_util import OsUtil
from hut_10sqft.suco_installer import CompInitSetupConfig

class DebianSetup(ShellCapableOsSetup):
    _PIP_PKG_ROSDEP = "rosdep"
    _DEB_CAPS_CTRL_UTIL = "gnome-tweaks"
    _PKG_ANTIGRAVITY_CLI = "antigravity-cli"
    _DEBS_MOZC = ["emacs-mozc", "emacs-mozc-bin", "ibus-mozc", "mozc-utils-gui", "mozc-server"]
    #_DEBS_VIRTUALBOX = ["virtualbox-guest-additions-iso", "virtualbox-qt"]
    _DEBS_VIRTUALBOX = []  # Keep this blank before https://github.com/kinu-garage/hut_10sqft/issues/1401
    _DEBS_DOCKER = [
        "docker-ce",
        "docker-ce-cli",
        "containerd.io",
        "docker-buildx-plugin",
        "docker-compose-plugin",
    ]
    _DEBS_DOCKER_PREREQ = ["ca-certificates", "curl"]

    _DEBIAN_DEB_DEPS = [
                "aptitude",
                "gh",
                "colorized-logs",
                "dconf-editor",
                "evince",
                "flameshot",
                _DEB_CAPS_CTRL_UTIL,  # Primarily for swapping Caps and Ctrl keys
                "gitk",
                "ibus",
                "kazam",              # https://github.com/kinu-garage/hut_10sqft/issues/1006 etc.
                "libavahi-compat-libdnssd1",
                "libreoffice-draw",   # https://github.com/kinu-garage/hut_10sqft/issues/1357
                "locate",
                "lvm2",               # https://github.com/kinu-garage/hut_10sqft/issues/1341
                "mpv",                # https://github.com/kinu-garage/hut_10sqft/issues/1261
                "pdftk-java",
                "psensor",
                #"python3-rosdep",  # Without ROS' apt source, apt would install python3-rosdep2, which is NOT the officially maintained pkg. See https://discourse.ros.org/t/upstream-packages-increasingly-becoming-a-problem/10902/25
                "ptex-base",
                "smartmontools",      # https://github.com/kinu-garage/hut_10sqft/issues/871#issuecomment-2616691942, https://github.com/kinu-garage/hut_10sqft/issues/1135#issuecomment-2898229006, https://github.com/kinu-garage/hut_10sqft/issues/1341#issuecomment-3559791999
                "synaptic",
                "x11-utils",          # https://github.com/kinu-garage/hut_10sqft/issues/1520 (xwininfo for window layout restore)
                "xbindkeys",
                "xsel",     # https://github.com/kinu-garage/hut_10sqft/issues/1077
                "vulkan-tools",       #https://github.com/kinu-garage/hut_10sqft/issues/1317#issuecomment-3531300663
                "whois",
                ] + _DEBS_MOZC + _DEBS_VIRTUALBOX
    _OS_TYPE = OsUtil.TYPE_LINUX_DISTRO_DEBIAN
    _PIP_PKGS = ["pipx"]
    PATH_SWAPFILE = "/swapfile"
    SIZE_SWAPFILE_GB_DEFAULT = 16

    def __init__(self, os_name=_OS_TYPE, args_in: argparse.Namespace=None, default_userid=CompInitSetupConfig.VAL_USERID_DEFAULT):
        # This variable might be accessed in `super().__init__` so
        # defined prior to the call. Might not be a good practice though.
        self._apt_updated = False

        super().__init__(os_name, args_in, default_userid=default_userid)
        self._os_name = os_name
        if hasattr(self, "_args_in") and self._args_in is not None:
            if hasattr(self._args_in, "user_id") and not hasattr(self._args_in, "_user_id"):
                self._args_in._user_id = self._args_in.user_id

    @property
    def apt_updated(self):
        return self._apt_updated

    @apt_updated.setter
    def apt_updated(self, value):
        self._apt_updated = value

    def setup_vscode(self, path_installer: str) -> str:
        """
        @return: Path to the 'code' executable, None if installation was unsuccessful.
        @see https://code.visualstudio.com/blogs/2020/12/03/chromebook-get-started
        @raise ReferenceError: if setting up failed.
        """
        if not path_installer:
            raise ValueError(f"'path_installer' is empty.")

        self.install_deps_adhoc("gnome-keyring")
        cmd_install = f"dpkg -i {path_installer}"
        OsUtil.subproc_bash(cmd_install, does_sudo=True)

        # Returning the verification result
        return OsUtil.which("code")

    def setup_terminal_configs(self, abspath_local_perm_conf: str):
        _CONFFILE_NAME_SHORTCUT = "terminal_shortcuts.dconf"
        _abspath_conf_dir = os.path.join(abspath_local_perm_conf, "dconf")
        _conf_abspath = os.path.join(_abspath_conf_dir, _CONFFILE_NAME_SHORTCUT)
        _cmd = f"dconf load /org/gnome/terminal/ < {_conf_abspath}"
        OsUtil.subproc_bash(_cmd, does_sudo=False, print_stdout_err=True, logger=self._logger)

        _MSG_NOTE_TERMINAL_CONF_VISUAL_NOT_DONE = (f"""Configs of the visual of the Terminal needs to be done manually """
                                                   """ either using (recommended) Terminal's GUI on 'Preference' or using `dconf` and the premade config files,"""
                                                   f""" which you can find in '{_abspath_conf_dir}'. See https://github.com/kinu-garage/hut_10sqft/issues/174#issuecomment-3003542573""")
        self._logger.warning(_MSG_NOTE_TERMINAL_CONF_VISUAL_NOT_DONE)
        self.add_runtime_issue(_MSG_NOTE_TERMINAL_CONF_VISUAL_NOT_DONE)

    def setup_ros_installer_src(self):
        self._logger.warning(f"On '{self._OS_TYPE}' no prebuilt ROS installer pkgs are available so skipping.")

    def exec_rosdep_update(self, path_ws, pkg_rosdep=_PIP_PKG_ROSDEP, init_rosdep=False):
        """
        @summary: As of 202505 this method is only targetting Debian/Ubuntu OSes.
        @param init_rosdep: If `True`, then `rosdep init` also executes.
        """
        self.setup_ros_installer_src()
        self.install_deps_adhoc(deb_pkgs=[pkg_rosdep])

        if init_rosdep:
            OsUtil.setup_rosdep()
        os.chdir(path_ws)
        self._logger.info(f"Changed directory to '{path_ws}' to run 'rosdep install' against the manifest that defines dependencies")
        output, error, bash_return_code = OsUtil.subproc_bash("rosdep install --from-paths . --ignore-src -r -y --verbose")
        if bash_return_code != 0:
            self.add_runtime_issue(f"'rosdep install' failed.\n\tOutput: {output}\n\tError: {error}")
        else:
            self.add_runtime_issue(f"'rosdep install' succeeded.\n\tOutput: {output}\n\tError: {error}")
        
    def setup_rosdep_and_run(self, path_ws, pkg_rosdep=_PIP_PKG_ROSDEP, init_rosdep=False):
        """
        @note: For Debian OS, install rosdep via pip instead of the older apt package.
          Ubuntu still uses its apt-based rosdep package path.
        """
        self.setup_ros_installer_src()
        # Install deb dependencies that cannot be installed in the batch
        # installation step that is planned later in this sequence.
        self.install_deps_adhoc(deb_pkgs=["python3-pip"], pip_pkgs=[pkg_rosdep] + self._PIP_PKGS)

        self.exec_rosdep_update(path_ws, pkg_rosdep, init_rosdep)

    def nonrosdep_deps(self) -> tuple[list[str], list[str]]:
        """@override"""
        return self._DEBIAN_DEB_DEPS, self._PIP_PKGS

    def _install_deps_adhoc_debian(self, deb_pkgs=[], pip_pkgs=[], allow_pip_break=False):
        OsUtil.apt_install(deb_pkgs, self._logger)
        self._logger.info(f"pip_pkgs: {pip_pkgs}")
        OsUtil.install_pip_adhoc(pip_pkgs, allow_break=allow_pip_break)
        # TODO self.add_runtime_issue(f"'rosdep install' failed.\n\tOutput: {output}\n\tError: {error}")

    @staticmethod
    def _make_executable_for_readers(path: str):
        mode = os.stat(path).st_mode
        if not (mode & stat.S_IRUSR):
            raise PermissionError(f"Cannot grant execute permission on '{path}' without owner read permission.")
        exec_bits = stat.S_IXUSR
        if mode & stat.S_IRGRP:
            exec_bits |= stat.S_IXGRP
        if mode & stat.S_IROTH:
            exec_bits |= stat.S_IXOTH
        os.chmod(path, mode | exec_bits)

    def setup_antigravity_cli(self):
        """
        @summary: Install the Antigravity CLI and make sure its user-local binary path is available in shell startup files.
        """
        self.install_deps_adhoc(deb_pkgs=["curl", "gh"], pip_pkgs=[])
        path_user_home = getattr(self, "_user_home_dir", os.path.expanduser("~"))
        path_antigravity_bin = os.path.join(path_user_home, ".local", "bin")
        self._logger.info(f"Ensuring Antigravity CLI bin directory '{path_antigravity_bin}' is on PATH.")
        path_export = f'export PATH="{path_antigravity_bin}:$PATH"'
        path_bashrc = os.path.join(path_user_home, ".bashrc")
        if not os.path.exists(path_bashrc):
            with open(path_bashrc, "w", encoding="utf-8") as fh:
                fh.write("")
        with open(path_bashrc, "a+", encoding="utf-8") as fh:
            fh.seek(0)
            existing = fh.read()
            if path_export not in existing:
                fh.write(f"\n# Added by hut_10sqft for Antigravity CLI\n{path_export}\n")

        path_agy = os.path.join(path_antigravity_bin, "agy")
        # Clean up dangling symlink or identified corrupt stub (e.g. empty or bare shebang) so the official installer does not skip
        if os.path.islink(path_agy) and not os.path.exists(path_agy):
            try:
                os.remove(path_agy)
                self._logger.info(f"Removed broken symlink at '{path_agy}'.")
            except OSError as e:
                self._logger.warning(f"Could not remove broken symlink '{path_agy}': {e}")
        elif os.path.isfile(path_agy) and not os.path.islink(path_agy):
            try:
                if os.path.getsize(path_agy) <= 50:
                    with open(path_agy, "r", encoding="utf-8", errors="ignore") as fh:
                        content = fh.read().strip()
                    if content in ("", "#!/bin/sh", "#!/bin/bash"):
                        self._logger.warning(f"Removing identified corrupt stub agy file at '{path_agy}'.")
                        os.remove(path_agy)
            except OSError as e:
                self._logger.warning(f"Could not inspect or remove '{path_agy}': {e}")

        # Check if agy is already installed in ~/.gemini/bin/agy and symlink to ~/.local/bin/agy if needed
        path_gemini_agy = os.path.join(path_user_home, ".gemini", "bin", "agy")
        if not os.path.exists(path_agy) and os.path.isfile(path_gemini_agy) and os.access(path_gemini_agy, os.X_OK):
            try:
                os.makedirs(path_antigravity_bin, exist_ok=True)
                os.symlink(path_gemini_agy, path_agy)
                self._logger.info(f"Symlinked '{path_agy}' -> '{path_gemini_agy}'.")
            except OSError as e:
                self._logger.warning(f"Failed to symlink '{path_gemini_agy}' to '{path_agy}': {e}")

        if os.path.exists(path_agy) and not os.access(path_agy, os.X_OK):
            try:
                self._make_executable_for_readers(path_agy)
                self._logger.info(f"Repaired executable permissions on '{path_agy}'.")
            except OSError as e:
                self._logger.warning(f"Could not set execute permissions on '{path_agy}': {e}")

        if not (os.path.exists(path_agy) and os.access(path_agy, os.X_OK)):
            cmd_install_antigravity = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
            self._logger.info(f"Installing the Antigravity CLI using the official installer: '{cmd_install_antigravity}'")
            OsUtil.subproc_bash(cmd_install_antigravity, does_sudo=False, logger=self._logger)
            if os.path.exists(path_agy) and not os.access(path_agy, os.X_OK):
                try:
                    self._make_executable_for_readers(path_agy)
                except OSError as e:
                    self._logger.warning(f"Could not set execute permissions on '{path_agy}': {e}")

        if not (os.path.exists(path_agy) and os.access(path_agy, os.X_OK)):
            raise RuntimeError(f"Antigravity CLI installation did not produce an executable binary at '{path_agy}'.")

        try:
            output, error, bash_return_code = OsUtil.subproc_bash("gh auth status", does_sudo=False, logger=self._logger)
            if bash_return_code != 0:
                raise RuntimeWarning(f"'gh auth status' did not succeed. Please run 'gh auth login' manually.\nOutput: {output}\nError: {error}")
            self._logger.info("GitHub CLI authentication is already available.")
        except Exception as e:
            self.add_runtime_issue(e)
            self._logger.warning(f"GitHub CLI authentication is not confirmed yet. Please run 'gh auth login'. Error: {str(e)}")

    def install_deps_adhoc(self, deb_pkgs, pip_pkgs="", allow_pip_break=False, snap_pkgs: list[str]=[]):
        """
        @summary: Install the packages that cannot be installed by batch using
            'rosdep install'. Example is 'python3-rosdep' itself.
        @param deb_pkgs: [str] intended but if a str without being in a list format nor whitespace,
            then it should be accepted as well, as it'll be internally converted to a list.
        @param pip_pkgs: Same applies as 'deb_pkgs'.
        @param allow_break: If True, `pip` runs with '--break-system-packages' option.
        """
        self.apt_update()
        self._install_deps_adhoc_debian(deb_pkgs, pip_pkgs, allow_pip_break)

    def create_data_dir(self, dirs_tobe_made):
        self._logger.info("Making directories historically been in use: {}".format(dirs_tobe_made))
        for dir in dirs_tobe_made:
            try:
                os.mkdir(dir)
            except FileExistsError as e:
                self._logger.warning("{}\nIgnore and moving on for now.".format(str(e)))
                self.add_runtime_issue(e)

    def git_clone_impl(self, repo_to_clone, dir_cloned_at, branch=""):
        _option = ""
        if branch:
            _option = "-b" + " " + branch
        OsUtil.subproc_bash(f"git clone {repo_to_clone} {dir_cloned_at} {_option}", does_sudo=False, print_stdout_err=True)

    def setup_ssh(self, skip=False, path_local_conf_repo=""):
        """
        @raise RuntimeException: When ssh server not confirmed to be running.
        """
        self._logger.info(f"On {OsUtil.TYPE_OS_LINUX} type of OS, where 'rosdep install' should function (?), \
                          SSH server should be enabled when a set of relevant pkgs get installed via 'rosdep'.")
        if skip:
            self._logger.warning(f"User chose to skip ssh setup.")
            return

        # Verify ssh server is up and running.
        try:
            OsUtil.is_ssh_server()
        except Exception as e:
            raise e

    def setup_oracle_java(self):
        self._logger.warning("""The following should be done manually, mainly due to license operation that is hard to automate, in order to set up Oracle Java that is required by Eclipse:

    # Refs:
    # - http://askubuntu.com/a/651045/24203
    # - http://superuser.com/a/939651/106974
    ## sudo add-apt-repository ppa:webupd8team/java
    ## apt update && apt-get install -y oracle-java8-installer
    ## sudo apt install oracle-java8-set-default
""")

    def run(self, host_config, conf_repo_remote, conf_base_path=""):
        super().run(host_config, conf_repo_remote, conf_base_path)
        self.setup_oracle_java()
        try:
            self.setup_swapfile(
                size_gb=getattr(self._args_in, "swap_size_gb", self.SIZE_SWAPFILE_GB_DEFAULT),
                skip=getattr(self._args_in, "skip_swap", False))
        except (RuntimeWarning, RuntimeError, OSError) as e:
            self.add_runtime_issue(e)

    def setup_swapfile(self, size_gb: int=SIZE_SWAPFILE_GB_DEFAULT, path_swapfile: str=PATH_SWAPFILE, skip=False) -> bool:
        """
        @summary: Resize the swapfile to `size_gb` GiB and persist it. Safe to re-run; no-op when already sized.
        @return bool: `True` if the swapfile was (re)created.
        @raise RuntimeWarning: When a precondition is not met. Nothing is changed in that case.
        @raise RuntimeError: When a command fails midway.
        @see https://github.com/kinu-garage/essay_in_idleness/issues/558
        """
        if skip:
            self._logger.info("Skipping swapfile setup as 'skip' is set to True.")
            return False
        return OsUtil.setup_swapfile(size_gb, path_swapfile=path_swapfile, logger=self._logger)

    def apt_update(self, force=False):
        if self.apt_updated and not force:
            self._logger.warning("'apt update' was already done before. Skipping")
            return
        cmd = f"apt update"
        _out, _err, retcode = OsUtil.subproc_bash(cmd, does_sudo=True)
        if retcode != 0:
            raise subprocess.CalledProcessError(
                returncode = retcode,
                cmd = cmd,
                stderr = _err)
        self.apt_updated = True

    def setup_docker(self, userid_os="", skip=False):
        """
        @summary: Set up Docker CE via official Docker apt repository.
        @see: https://docs.docker.com/engine/install/ubuntu/
        @see: https://docs.docker.com/engine/install/debian/
        @see: https://github.com/kinu-garage/hut_10sqft/issues/1484
        """
        if skip:
            self._logger.info("Skipping Docker setup as 'skip' is set to True.")
            return

        if not userid_os:
            userid_os = getattr(getattr(self, "_args_in", None), "user_id", "") or pwd.getpwuid(os.getuid()).pw_name

        if userid_os and not re.fullmatch(r"[a-zA-Z0-9_.][a-zA-Z0-9_.-]*(?:[@\\/][a-zA-Z0-9_.-]+)*\$?", userid_os):
            raise ValueError(f"Invalid username: '{userid_os}'")

        # Clean up conflicting Docker snap package if present (issue #1484)
        if OsUtil.which("snap"):
            _, _, ret_snap = OsUtil.subproc_bash("snap list docker")
            if ret_snap == 0:
                self._logger.warning("Conflicting Docker snap package detected. Removing docker snap to prioritize Docker CE APT.")
                _out_snap, _err_snap, ret_remove = OsUtil.subproc_bash("snap remove docker", does_sudo=True, logger=self._logger)
                if ret_remove != 0:
                    msg = f"Failed to remove conflicting docker snap package (exit code {ret_remove}): {_err_snap}"
                    self._logger.error(msg)
                    err = RuntimeError(msg)
                    self.add_runtime_issue(err)
                    raise err

        try:
            res = self._is_docker_setup()
            _out_dpkg, _err_dpkg, ret_dpkg = OsUtil.subproc_bash("dpkg -s docker-ce")
            is_ce_installed = (ret_dpkg == 0 and "Status: install ok installed" in _out_dpkg)
            if (res is True or res == 0) and is_ce_installed:
                self._logger.info("Looks like Docker CE setup is already completed.")
                return
            elif (res is True or res == 0) and not is_ce_installed:
                self._logger.info("Docker command is available, but 'docker-ce' package is not installed. Proceeding with Docker CE setup.")
        except RuntimeWarning as e:
            self._logger.info(f"Docker setup check: {str(e)}. Proceeding with Docker setup.")

        # Determine target distro (ubuntu or debian)
        os_identifier = (
            getattr(self, "_os_name", "") or
            getattr(self, "_os", "") or
            getattr(getattr(self, "_args_in", None), "os_distro", "") or
            ""
        ).lower()
        distro = "ubuntu" if "ubuntu" in os_identifier else "debian"

        # 1. Install prerequisites
        try:
            OsUtil.apt_install(self._DEBS_DOCKER_PREREQ, logger=self._logger)
        except RuntimeWarning as e:
            msg = f"Failed to install Docker prerequisites: {e}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err

        # 2. Add Docker's official GPG key
        _out, _err, ret = OsUtil.subproc_bash("install -m 0755 -d /etc/apt/keyrings", does_sudo=True, logger=self._logger)
        if ret != 0:
            msg = f"Failed to create /etc/apt/keyrings directory with exit code {ret}: {_err}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err

        _out, _err, ret = OsUtil.subproc_bash(
            f"curl -fsSL https://download.docker.com/linux/{distro}/gpg -o /etc/apt/keyrings/docker.asc",
            does_sudo=True,
            logger=self._logger
        )
        if ret != 0:
            msg = f"Failed to download Docker GPG key with exit code {ret}: {_err}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err

        _out, _err, ret = OsUtil.subproc_bash("chmod a+r /etc/apt/keyrings/docker.asc", does_sudo=True, logger=self._logger)
        if ret != 0:
            msg = f"Failed to set permissions on Docker GPG key with exit code {ret}: {_err}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err

        # 3. Add Docker CE repository
        repo_line = (
            f"deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] "
            f"https://download.docker.com/linux/{distro} "
            f"$(. /etc/os-release && echo \"${{UBUNTU_CODENAME:-$VERSION_CODENAME}}\") stable"
        )
        _out, _err, ret = OsUtil.subproc_bash(f'echo "{repo_line}" > /etc/apt/sources.list.d/docker.list', does_sudo=True, logger=self._logger)
        if ret != 0:
            msg = f"Failed to write Docker repository configuration with exit code {ret}: {_err}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err

        # 4. Remove obsolete / conflicting packages if present
        conflicting_candidates = [
            "docker-engine",
            "lxc-docker",
            "docker.io",
            "docker-doc",
            "docker-compose",
            "docker-compose-v2",
            "podman-docker",
            "containerd",
            "runc",
        ]
        installed_conflicts = []
        for pkg in conflicting_candidates:
            _out_chk, _, ret_chk = OsUtil.subproc_bash(f"dpkg -s {pkg}")
            if ret_chk == 0 and "Status: install ok installed" in _out_chk:
                installed_conflicts.append(pkg)

        if installed_conflicts:
            pkgs_str = " ".join(installed_conflicts)
            self._logger.warning(f"Conflicting Docker packages detected: {pkgs_str}. Removing them prior to Docker CE install.")
            _out_rm, _err_rm, ret_rm = OsUtil.subproc_bash(
                f"apt remove -y {pkgs_str}",
                does_sudo=True,
                non_interactive=True,
                logger=self._logger
            )
            if ret_rm != 0:
                msg = f"Failed to remove conflicting Docker packages ({pkgs_str}) with exit code {ret_rm}: {_err_rm}"
                self._logger.error(msg)
                err = RuntimeError(msg)
                self.add_runtime_issue(err)
                raise err

        # 5. Update package index and install Docker CE packages
        try:
            self.apt_update(force=True)
        except subprocess.CalledProcessError as e:
            msg = f"Failed to update package index for Docker CE: {e.stderr or e}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err
        try:
            OsUtil.apt_install(self._DEBS_DOCKER, logger=self._logger)
        except RuntimeWarning as e:
            msg = f"Failed to install Docker CE packages: {e}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err

        # 6. Create docker group and add user
        _out, _err, ret = OsUtil.subproc_bash("groupadd -f docker", does_sudo=True, logger=self._logger)
        if ret != 0:
            msg = f"Failed to create 'docker' group with exit code {ret}: {_err}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err

        if userid_os:
            quoted_user = shlex.quote(userid_os)
            _out, _err, ret = OsUtil.subproc_bash(f"usermod -aG docker {quoted_user}", does_sudo=True, logger=self._logger)
            if ret != 0:
                msg = f"Failed to add user '{userid_os}' to 'docker' group with exit code {ret}: {_err}"
                self._logger.error(msg)
                err = RuntimeError(msg)
                self.add_runtime_issue(err)
                raise err

        # 7. Start and enable Docker service
        OsUtil.subproc_bash("systemctl enable --now docker || service docker start", does_sudo=True)

        # 8. Update cached docker executable
        self._exec_docker = OsUtil.which("docker")

        # 9. Verify installation
        _out, _err, ret = OsUtil.subproc_bash("docker run --rm hello-world", does_sudo=True, logger=self._logger)
        if ret == 0:
            self._logger.info("Docker setup completed and verified successfully.")
        else:
            msg = f"Docker setup completed, but 'docker run hello-world' verification failed with exit code {ret}: {_err}"
            self._logger.error(msg)
            err = RuntimeError(msg)
            self.add_runtime_issue(err)
            raise err
    
    def _setup_git(self):
        self.install_deps_adhoc(deb_pkgs=["python3-git"])
        # If git had not been installed yet prior to the one line above,
        # then its executable hadn't been available either.
        self._which_git = OsUtil.which("git")

    def setup_configs(
            self,
            host_config: HostConf,
            abs_path_confdir: str=ShellCapableOsSetup._PATH_DEFAULT_CONFIG_CONFDIR,
            abs_path_private_confdir: str=ShellCapableOsSetup._PATH_DEFAULT_PERMANENT_CONF_REPO):
        path_autostart = os.path.join(self._user_home_dir, ".config", "autostart")
        if os.path.lexists(path_autostart) and os.path.islink(path_autostart) and os.path.isfile(path_autostart):
            os.remove(path_autostart)
            self._logger.info(f"Removed legacy autostart file symlink (likely created by SUCO) at '{path_autostart}' before setting up new configs under a dir of the same name.")

        pairs_conf_autostart = [
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "gnome-system-monitor.desktop"),
                path_dest=os.path.join(self._user_home_dir, ".gconf", "apps", "gnome-system-monitor.desktop"),
                is_symlink=True),
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "indicator-multiload.desktop"),
                path_dest=os.path.join(self._user_home_dir, ".config", "autostart", "indicator-multiload.desktop"),
                is_symlink=True),
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "xhost-local-root.desktop"),
                path_dest=os.path.join(self._user_home_dir, ".config", "autostart", "xhost-local-root.desktop"),
                is_symlink=True),
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "gnome-terminal.desktop"),
                path_dest=os.path.join(self._user_home_dir, ".config", "autostart", "gnome-terminal.desktop"),
                is_symlink=True),
            ]
        for conf in pairs_conf_autostart:
            self.setup_file(conf)

        pairs_conf_bash = [
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "bash", host_config.bash_cfg),
                path_dest=os.path.join(self._user_home_dir, ".bashrc"),
                is_symlink=True),
            ]
        for c in pairs_conf_bash:
            self.setup_file(c, overwrite=True)

        pairs_conf_tools = [
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "gnome-system-monitor.desktop"),
                path_dest=os.path.join(self._user_home_dir, ".gconf", "apps", "gnome-system-monitor.desktop"),
                is_symlink=True),
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "indicator-multiload.desktop"),
                path_dest=os.path.join(self._user_home_dir, ".gconf", "apps", "indicator-multiload.desktop"),
                is_symlink=True),
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "tmux_default.conf"),
                path_dest=os.path.join(self._user_home_dir, ".tmux.conf"),
                is_symlink=True),
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "emacs", host_config.emacs_cfg),
                path_dest=os.path.join(self._user_home_dir, ".emacs"),
                is_symlink=True),
            ConfigDispatch(
                path_source=os.path.join(abs_path_confdir, "dot_xbindkeysrc"),
                path_dest=os.path.join(self._user_home_dir, ".xbindkeysrc"),
                is_symlink=True),
            ]
        for c in pairs_conf_tools:
            self.setup_file(c)

    def generate_symlinks(self, rootpath_symlinks, path_user_home):
        pairs_symlinks = [
            ConfigDispatch(
                path_source=os.path.join(path_user_home, "link", "Career", "JobTaken", "closer-r.com"),
                path_dest=os.path.join(rootpath_symlinks, "CLR"),
                is_symlink=True),
            ]
        return pairs_symlinks
    
    def verify_deb_installed(self, deb_pkg_name: str):
        """
        @summary: Verifies if `deb_pkg_name` package is installed.
        @exception RuntimeError: If `deb_pkg_name` package is not installed.
        """
        cmd = f"apt-cache policy {deb_pkg_name}"
        output, error, bash_return_code = OsUtil.subproc_bash(cmd, does_sudo=True)
        if bash_return_code != 0:
            raise RuntimeError(f"Package '{deb_pkg_name}' is not installed.")
        self._logger.info(f"Package '{deb_pkg_name}' seems already installed. \n\tCMD executed: {cmd}\n\tOutput: {output}")

    def swap_caps_ctrl(self):
        """
        @summary: Installs S/Ws that are needed to swap Caps Lock and Ctrl keys, and configures the swap via gsettings.
        @raise RuntimeError: If configuring Caps/Ctrl swap via gsettings fails.
        """
        self.verify_deb_installed(self._DEB_CAPS_CTRL_UTIL)
        cmd = "gsettings set org.gnome.desktop.input-sources xkb-options \"['ctrl:swapcaps']\""
        output, error, bash_return_code = OsUtil.subproc_bash(cmd, does_sudo=False, logger=self._logger)
        if bash_return_code != 0:
            _URL_INSTRUCTION_CAPS_CTRL = "https://github.com/kinu-garage/hut_10sqft/issues/1230#issuecomment-2994825273"
            self._logger.warning(
                f"Failed to automatically set Caps/Ctrl swap via '{cmd}'.\n\tOutput: {output}\n\tError: {error}\n"
                f"Following {_URL_INSTRUCTION_CAPS_CTRL}, setup manually the swap of Caps Lock and Ctrl keys.")
            raise RuntimeError(f"Failed to configure Caps/Ctrl swap via gsettings: {error}")
        self._logger.info(f"Configured Caps Lock and Ctrl swap via gsettings: '{cmd}'")

    def _install_system_file(self, path_source: str, path_dest: str, mode: str = "644"):
        """
        @summary: Copy a configuration file to a system directory requiring sudo.
        """
        dest_dir = os.path.dirname(path_dest)
        OsUtil.subproc_bash(f"mkdir -p {dest_dir}", does_sudo=True, logger=self._logger)
        OsUtil.subproc_bash(f"cp {path_source} {path_dest}", does_sudo=True, logger=self._logger)
        if mode:
            OsUtil.subproc_bash(f"chmod {mode} {path_dest}", does_sudo=True, logger=self._logger)
        self._logger.info(f"Installed system config file from '{path_source}' to '{path_dest}' with mode {mode}")

    def _update_initramfs(self):
        """
        @summary: Update initramfs to ensure early modprobe settings take effect.
        """
        cmd = "update-initramfs -u"
        self._logger.info(f"Updating initramfs: '{cmd}'")
        output, error, return_code = OsUtil.subproc_bash(cmd, does_sudo=True, logger=self._logger)
        if return_code != 0:
            raise RuntimeError(f"Failed to update initramfs.\n\tOutput: {output}\n\tError: {error}")

    def _reload_udev_rules(self):
        """
        @summary: Reload and trigger udev rules.
        """
        cmd = "udevadm control --reload-rules && udevadm trigger"
        self._logger.info(f"Reloading udev rules: '{cmd}'")
        output, error, return_code = OsUtil.subproc_bash(cmd, does_sudo=True, logger=self._logger)
        if return_code != 0:
            raise RuntimeError(f"Failed to reload udev rules.\n\tOutput: {output}\n\tError: {error}")

    def _systemctl_daemon_reload(self):
        """
        @summary: Reload systemd manager configuration.
        """
        cmd = "systemctl daemon-reload"
        self._logger.info(f"Reloading systemd daemon: '{cmd}'")
        output, error, return_code = OsUtil.subproc_bash(cmd, does_sudo=True, logger=self._logger)
        if return_code != 0:
            raise RuntimeError(f"Failed to reload systemd daemon.\n\tOutput: {output}\n\tError: {error}")

