#!/usr/bin/env python3
"""cooker.py: meta build tool for Yocto Project based Linux embedded systems."""

import argparse
import glob
import hashlib
import importlib.resources
import json
import os
import re
import shlex
import shutil
import sys
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlparse

import jsonschema
import pyjson5

from .distro import AragoDistro, Distro, NoPokyDistro, PokyDistro
from .log_format import LogFormat, LogMarkdownFormat, LogTextFormat
from .os_calls import DryRunOsCalls, OsCalls, OsCallsBase

__version__ = "1.6.0"
BITBAKE_VERSION_MINIMUM = 2
SLSA_PROVENANCE_PREDICATE = "https://slsa.dev/provenance/v1"
IN_TOTO_STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
SLSA_BUILD_TYPE = (
    "https://github.com/cpb-/yocto-cooker/blob/master/doc/slsa-buildtype-v1.md"
)


def debug(*args):
    if CookerCall.DEBUG:
        print(*args, file=sys.stderr)


def info(*args):
    print("# ", end="")
    print(*args)
    sys.stdout.flush()


def warn(*args):
    print("WARN:", *args, file=sys.stderr)


def fatal_error(*args):
    print("FATAL:", *args, file=sys.stderr)
    sys.exit(1)


def merge_dicts(base, other):
    for k, v in other.items():
        if isinstance(v, Mapping):
            base[k] = merge_dicts(base.get(k, {}), v)
        elif isinstance(v, list) and isinstance(base.get(k), list):
            base[k] += v
        else:
            base[k] = v
    return base


class Config:
    DEFAULT_MENU_CACHE_DIR = ".cookercache/"
    DEFAULT_CONFIG_FILENAME = ".cookerconfig"
    DEFAULT_CONFIG = {
        "menu": "",
        "additional_menus": list(),
        "layer-dir": "layers",
        "build-dir": "builds",
        "dl-dir": "downloads",
        "sstate-dir": "sstate-cache",
        "cooker-config-version": 2,
    }
    CURRENT_CONFIG_VERSION = 2

    def __init__(self):
        debug("Looking for", Config.DEFAULT_CONFIG_FILENAME)

        self.filename = os.path.join(os.getcwd(), self.DEFAULT_CONFIG_FILENAME)

        path = os.getcwd().split(os.sep)
        while path:
            filename = "/" + os.path.join(*path, self.DEFAULT_CONFIG_FILENAME)

            debug(" Trying", filename)

            if os.path.isfile(filename):
                debug("  Found")

                self.filename = filename

                found = False
                try:
                    with open(self.filename, encoding="utf-8") as json_file:
                        self.cfg = json.load(json_file)

                    found = True

                except Exception as e:
                    fatal_error("configuration load error", e)

                if found:
                    self.check_and_migrate_config()
                    self.path = "/".join(path)
                    return

                break

            path.pop()  # cd ..

        self.cfg = self.DEFAULT_CONFIG.copy()
        self.path = ""

        debug("No config-file found. Will be using", self.filename)

    def check_and_migrate_config(self):
        config_version = self.cfg.get("cooker-config-version", 0)
        if config_version == self.CURRENT_CONFIG_VERSION:
            return

        debug(
            f"migrating cookerconfig from {config_version}"
            + f" to {self.CURRENT_CONFIG_VERSION}"
        )

        # here we add changes incrementally from one version to another (do not elif)

        # from 0 to 1 we added the sstate-dir
        if config_version == 0:
            if (
                "sstate-dir" not in self.cfg
            ):  # intermediate version where sstate-dir was added
                self.cfg["sstate-dir"] = self.DEFAULT_CONFIG["sstate-dir"]
            config_version = 1

        if config_version == 1:
            if (
                "additional_menus" not in self.cfg
            ):  # intermediate version where sstate-dir was added
                self.cfg["additional_menus"] = self.DEFAULT_CONFIG["additional_menus"]
            config_version = 2

        # cooker-config-version is updated
        self.cfg["cooker-config-version"] = config_version

        self.save()

    def project_root(self):
        return os.path.dirname(self.filename)

    def wipe_unreferenced_cooker_cache(self):
        """Drop immutable menu copies if they exist.

        Drop .cookercache/ if it's empty afterwards.
        """
        if self.menu_cache_dir.exists() and self.menu_cache_dir.is_dir():
            cached_files = [f for f in self.menu_cache_dir.iterdir() if f.is_file()]
            serialized = str(self.cfg)
            for cf in cached_files:
                if cf.name not in serialized:
                    cf.unlink(missing_ok=True)
            # get rid of the cache directory if it is empty
            if not any(self.menu_cache_dir.iterdir()):
                shutil.rmtree(self.menu_cache_dir)

    def create_immutable_copy(self, menu_file: Path) -> Path:
        """Create an immutable copy of a menu file

        to prevent changes or removal of the original file affecting following build
        steps.

        Raise a FileNotFoundError in case the menu_file does not exist.

        Return the path of the copied file.
        """
        if not menu_file.exists():
            msg = f"menu file '{menu_file}' does not exist"
            raise FileNotFoundError(msg)

        # create cache directory if it does not exist
        self.menu_cache_dir.mkdir(exist_ok=True)

        intermediate: Path

        with NamedTemporaryFile(mode="wb") as temp_file_handle:
            if menu_file.is_fifo():
                # file is a pseudo file and can only be read once
                with menu_file.open("rb") as menu_handle:
                    shutil.copyfileobj(menu_handle, temp_file_handle)
                # to avoid the necessity of reopening the temporary file
                # jump to position 0 in it again
                temp_file_handle.seek(0)
                intermediate = Path(temp_file_handle.name).absolute()
            else:
                intermediate = menu_file

            # filename = hash file
            with intermediate.open("rb") as handle:
                target_filename = file_digest(handle, "sha256").hexdigest()
            target_path = self.menu_cache_dir / target_filename

            # copy file to cachedir/filename
            shutil.copy(intermediate, target_path)
        return target_path

    def _interpret_path_str(self, path_string: str) -> str:
        """Interpret the provided string as absolute or relative path

        depending on it starting with a slash.

        Return the canonical path if it's absolute,
        return the relative path to the represented config file otherwise.
        """
        if path_string.startswith("/"):
            return os.path.realpath(path_string)
        return os.path.relpath(path_string, self.path)

    def set_menu(self, menu_file, *, mutable=True):
        interpreted_path_str = self._interpret_path_str(menu_file)
        self.cfg["menu"] = (
            interpreted_path_str
            if mutable
            else str(self.create_immutable_copy(Path(interpreted_path_str)))
        )

    def set_additional_menus(self, additional_menus: Iterable[Path], *, mutable=True):
        self.cfg["additional_menus"] = list()
        for menu_file in additional_menus:
            interpreted_path_str = self._interpret_path_str(str(menu_file))
            self.cfg["additional_menus"].append(
                interpreted_path_str
                if mutable
                else str(self.create_immutable_copy(Path(interpreted_path_str)))
            )

    @property
    def menu_cache_dir(self) -> Path:
        return Path(self.project_root()) / self.DEFAULT_MENU_CACHE_DIR

    def set_layer_dir(self, path):
        # paths in the config-file are relative to the project-dir
        self.cfg["layer-dir"] = os.path.relpath(path, self.project_root())

    def layer_dir(self, name=""):
        return os.path.join(self.project_root(), self.cfg["layer-dir"], name)

    def set_build_dir(self, path):
        self.cfg["build-dir"] = os.path.relpath(path, self.project_root())

    def build_dir(self, name=""):
        return os.path.join(self.project_root(), self.cfg["build-dir"], name)

    def set_dl_dir(self, path):
        self.cfg["dl-dir"] = os.path.relpath(path, self.project_root())

    def dl_dir(self):
        return os.path.join(self.project_root(), self.cfg["dl-dir"])

    def set_sstate_dir(self, path):
        self.cfg["sstate-dir"] = os.path.relpath(path, self.project_root())

    def sstate_dir(self, name=""):
        return os.path.join(self.project_root(), self.cfg["sstate-dir"], name)

    def _get_absolute_menu_path_str(self, menu_path_str: str) -> str:
        """Provide the absolute path of a menu based on it starting with a slash."""
        if menu_path_str.startswith("/"):
            return menu_path_str
        return str(self.path + "/" + menu_path_str)

    def menu(self):
        menu_path = self.cfg["menu"]
        return self._get_absolute_menu_path_str(menu_path)

    def additional_menus(self):
        additional_menus_path: list[str] = list()
        if "additional_menus" not in self.cfg:
            return additional_menus_path
        for menu_path in self.cfg["additional_menus"]:
            additional_menus_path.append(self._get_absolute_menu_path_str(menu_path))
        return additional_menus_path

    def save(self):
        debug("Saving configuration file")
        with open(self.filename, "w", encoding="utf-8") as json_file:
            json.dump(self.cfg, json_file, indent=4)

    def empty(self):
        return not self.cfg["menu"]


class BuildConfiguration:
    ALL: dict[str, "BuildConfiguration"] = {}

    # ruff: noqa: PLR0913 PLR0917
    def __init__(self, name, config, layers, local_conf, target, inherit):
        self.name_ = name
        self.config_ = config
        self.layers_ = layers
        self.local_conf_ = local_conf
        if type(target) is list:
            self.targets_ = target
        elif target:
            self.targets_ = [target]
        else:
            self.targets_ = []
        self.inherit_ = inherit

        self.parents_ = []  # first level parents
        self.ancestors_ = []  # all ancestors cleaned of duplicates

        BuildConfiguration.ALL[name] = self

    def targets(self):
        if not self.buildable():
            return None

        for build in [self] + self.ancestors_[::-1]:
            if build.targets_:
                return build.targets_

    def name(self):
        return self.name_

    def dir(self):
        return self.config_.build_dir("build-" + self.name_)

    def buildable(self):
        if self.name_.startswith("."):  # template
            return False

        return any(build.targets_ for build in self.ancestors_ + [self])

    def layers(self):
        layers = []

        for build in self.ancestors_ + [self]:
            for layer in build.layers_:
                if layer not in layers:
                    layers.append(layer)
                else:
                    debug(
                        f'ignored - duplicate layer for build "{build.name()}"'
                        + f': "{layer}"'
                    )

        return layers

    def local_conf(self):
        lines = []

        for build in self.ancestors_ + [self]:
            for new_line in build.local_conf_:
                if new_line in lines:
                    debug(
                        "ignored - duplicate line in local.conf for build"
                        + f' "{build.name()}": "{new_line}"'
                    )
                lines.append(new_line)

        return lines

    def set_parents(self):
        debug(f'setting first-level-parents of build "{self.name_}"')

        if self.inherit_:
            for parent_name in self.inherit_:
                if parent_name not in BuildConfiguration.ALL:
                    fatal_error(
                        f'build "{self.name}"\'s parent "{parent_name}"'
                        + " not found in builds-section"
                    )

                parent_instance = BuildConfiguration.ALL[parent_name]

                if parent_instance == self:
                    fatal_error(
                        f'"{self.name_}" inherits from itself, that is impossible'
                    )

                debug(f"adding {parent_instance.name()} as parent to {self.name()}")
                self.parents_.append(parent_instance)

    def get_ancestors(self, start, path=None):
        if path is None:
            path = list()
        path.append(self.name())

        parents = []

        if start in self.parents_:
            fatal_error(
                'recursive inheritance detected for "{}" via "{}"'.format(
                    start.name(), " -> ".join(path + [start.name()])
                )
            )

        for parent in self.parents_:
            new_parents = parent.get_ancestors(start, path) + [parent]

            for new_parent in new_parents:
                if new_parent in parents:
                    debug(
                        f'build "{self.name}" parent "{new_parent.name()}" inherited'
                        + " multiple times - ignoring"
                    )
                else:
                    parents.append(new_parent)

        path.pop()

        return parents


def resolve_parents():
    for _, build in BuildConfiguration.ALL.items():
        build.set_parents()

    for _, build in BuildConfiguration.ALL.items():
        build.ancestors_ = build.get_ancestors(build)

        debug(
            f'ancestors of build "{build.name()}": '
            f'"{[n.name() for n in build.ancestors_]}"'
        )


# ruff: noqa: PLR0904
class CookerCommands:
    """The class aggregates all functions representing a low-level cooker-command"""

    def __init__(self, config, menu):
        self.config = config
        self.menu = menu
        self.distro: Distro = PokyDistro()

        if menu:
            distros = {
                "nopoky": NoPokyDistro(),
                "poky": PokyDistro(),
                "arago": AragoDistro(),
            }
            name = menu.get("base-distribution")
            if name is None:
                name = self.detect_base_distribution()
            try:
                self.distro = distros[name.lower()]
            except KeyError:
                fatal_error(
                    f"base-distribution {name} is unknown; choose Poky, NoPoky, "
                    "or Arago in the menu."
                )

            # Update distro if custom distro is defined in menu
            self.update_override_distro()

    def detect_base_distribution(self):
        """Select the checkout layout when the menu does not specify one.

        Compare the actual checkout paths, including source ``dir`` overrides,
        because the repository URL can point to a mirror.
        """
        sources = self.menu["sources"]
        source_dirs = {self.local_dir_from_source(source)[0] for source in sources}
        poky = os.path.realpath(self.config.layer_dir("poky")) in source_dirs
        bitbake = os.path.realpath(self.config.layer_dir("bitbake")) in source_dirs
        oe_core = (
            os.path.realpath(self.config.layer_dir("openembedded-core")) in source_dirs
        )

        if poky and not (bitbake or oe_core):
            return "poky"
        if bitbake and oe_core and not poky:
            return "nopoky"
        if not (poky or bitbake or oe_core):
            # Older menus may list only extra layers, or have no sources at all.
            return "poky"

        fatal_error(
            "Cannot determine the base-distribution from the source directories. "
            "Use a Poky source in 'poky', or both BitBake in 'bitbake' and "
            "OE-Core in 'openembedded-core'. Otherwise set 'base-distribution' "
            "explicitly in the menu."
        )

    def run_hooks(self, event, build=None, extra_environment=None):
        """Run hooks for a lifecycle event, in menu order."""
        hooks = self.menu.get("hooks", {}).get(event, [])
        if not hooks:
            return

        default_dir = build.dir() if build else self.config.project_root()
        if build and not CookerCall.os.directory_exists(default_dir):
            CookerCall.os.create_directory(default_dir)

        for hook in hooks:
            command = [hook["command"], *hook.get("args", [])]
            directory = hook.get("dir", "")
            if not os.path.isabs(directory):
                directory = os.path.join(default_dir, directory)
            directory = os.path.realpath(directory)
            environment = hook.get("environment", {}).copy()
            environment["COOKER_PROJECT_DIR"] = os.path.realpath(
                self.config.project_root()
            )
            if build:
                environment["BUILD_NAME"] = build.name()
            if extra_environment:
                environment.update(extra_environment)

            info(f"Running {event} hook:", shlex.join(command))
            try:
                complete = CookerCall.os.subprocess_run(
                    command, directory, capture_output=False, env=environment
                )
            except OSError as e:
                fatal_error(f"Unable to execute {event} hook:", command[0], e)

            if complete.returncode != 0:
                if hook.get("status", "use") == "ignore":
                    warn(
                        f"{event} hook returned {complete.returncode}; "
                        "ignoring the exit status"
                    )
                else:
                    fatal_error(
                        f"{event} hook failed with exit status {complete.returncode}"
                    )

    def init(
        self,
        menu_name: str,
        layer_dir=None,
        build_dir=None,
        dl_dir=None,
        sstate_dir=None,
        additional_menus: list[Path] | None = None,
        *,
        immutable=None,
    ):
        """cooker-command 'init': (re)set the configuration file"""
        self.run_hooks("pre-init")
        mutable = not immutable
        self.config.set_menu(menu_name, mutable=mutable)
        self.config.set_additional_menus(additional_menus, mutable=mutable)
        self.config.wipe_unreferenced_cooker_cache()

        if layer_dir:
            self.config.set_layer_dir(layer_dir)

        if build_dir:
            self.config.set_build_dir(build_dir)

        if dl_dir:
            self.config.set_dl_dir(dl_dir)

        if sstate_dir:
            self.config.set_sstate_dir(sstate_dir)

        if additional_menus is None:
            additional_menus = list()

        self.config.save()
        self.run_hooks("post-init")

    def update(self):
        self.run_hooks("pre-update")
        info("Update layers in project directory")

        for source in self.menu["sources"]:
            self.update_source(source)
        self.run_hooks("post-update")

    def local_dir_from_source(self, source):
        if "dir" in source:
            local_dir = source["dir"]
        else:
            local_dir = None
            if "url" in source:
                try:
                    if "://" in source["url"]:
                        url = urlparse(source["url"])
                        local_dir = url.path[1:]
                    elif ":" in source["url"]:  # must be short URL
                        _, local_dir = source["url"].split(":", 2)
                    else:
                        raise ValueError("invalid source URL given")
                except Exception as e:
                    fatal_error("url-parse-error", source["url"], e)

        return os.path.realpath(self.config.layer_dir(local_dir)), source["url"]

    def update_source(self, source):
        method = "git"

        if "method" in source:
            method = source["method"]

        if method == "ignore":
            return

        local_dir, remote_dir = self.local_dir_from_source(source)

        branch = source.get("branch", "")
        rev = source.get("rev", "")

        if not os.path.isdir(local_dir):
            self.update_directory_initial(method, local_dir, remote_dir, branch, rev)

        if CookerCall.os.directory_exists(local_dir):
            self.update_directory(method, local_dir, remote_dir, branch, rev)

    @staticmethod
    def update_directory_initial(method, local_dir, remote_dir, branch, rev):
        info("Downloading source from ", remote_dir)
        if method == "git":
            complete = CookerCall.os.subprocess_run(
                ["git", "ls-remote", remote_dir], None
            )
            if complete.stdout is not None:
                refs = complete.stdout.decode("utf-8")
            else:
                refs = ""

            command = ["git", "clone", "--recurse-submodules", remote_dir, local_dir]
            if re.search("refs/tags/" + rev + "$", refs, re.MULTILINE):
                command.extend(["--branch", rev])
            elif branch:
                command.extend(["--branch", branch])

            complete = CookerCall.os.subprocess_run(command, None)
            if complete.returncode != 0:
                fatal_error(
                    "Unable to clone {}: {}".format(
                        remote_dir, complete.stderr.decode("utf-8", errors="replace")
                    )
                )

    @staticmethod
    def _run_git_command(cmd_list, directory):
        complete = CookerCall.os.subprocess_run(cmd_list, directory)
        if complete.returncode != 0:
            fatal_error(
                "Unable to run command: {} in {}: {}".format(
                    " ".join(cmd_list),
                    directory,
                    complete.stderr.decode("utf-8", errors="replace"),
                )
            )

    @staticmethod
    def update_directory(method, local_dir, has_remote, branch, rev):
        if method != "git":
            return

        if rev:
            info(f"Updating source {local_dir}... ")
            CookerCommands._run_git_command(["git", "fetch"], local_dir)
            CookerCommands._run_git_command(["git", "checkout", rev], local_dir)
        elif branch:
            warn(
                f'source "{local_dir}" has no "rev" field, the build will not'
                + " be reproducible!"
            )
            info(f"Updating source {local_dir}... ")
            if has_remote:
                CookerCommands._run_git_command(["git", "fetch", "--all"], local_dir)
            CookerCommands._run_git_command(["git", "checkout", branch], local_dir)
            if has_remote:
                CookerCommands._run_git_command(["git", "pull"], local_dir)
        else:
            warn(
                f'WARNING! source "{local_dir}" has no "rev" nor "branch" field, '
                + "the build will not be reproducible at all!"
            )

            info(f"Trying to update source {local_dir}... ")
            if has_remote:
                CookerCommands._run_git_command(["git", "pull"], local_dir)

        CookerCommands._run_git_command(
            ["git", "submodule", "update", "--recursive", "--init"], local_dir
        )

    def diff(self):
        for source in self.menu["sources"]:
            local_dir = self.local_dir_from_source(source)[0]
            source_name = os.path.basename(local_dir)
            debug(f"check the diff of the source {source_name}")

            if "rev" not in source:
                debug(f"no revision field in the menu file for source {source_name}")
                continue

            menu_rev = source["rev"]

            if not CookerCall.os.directory_exists(local_dir):
                warn(f"{local_dir} directory of source {source_name} does not exist")
                continue

            complete = CookerCall.os.subprocess_run(
                ["git", "describe", "--abbrev=7", "--tags", "--always", "--dirty"],
                local_dir,
            )
            if complete.returncode != 0:
                warn(
                    f"unable to get the current revision "
                    f"of the local source {local_dir}"
                )
                debug(complete.stderr.decode("utf-8", errors="replace"))
                continue

            local_rev = complete.stdout.strip().decode("utf-8", errors="replace")
            debug(f"menu revision: {menu_rev}, local revision: {local_rev}")
            if menu_rev != local_rev:
                print(f"{source_name}: {menu_rev} .. {local_rev}")

    def generate_build_config_from_menu(self, menu, build_name):
        """
        Generates the BuildConfiguration classes from the given menu version.
        Resolve the parents and returns the BuildConfiguration class of the build.

        Backup and restore the ALL BuildConfiguration class variable to avoid
        overwriting the existing content.
        """
        backup = BuildConfiguration.ALL
        BuildConfiguration.ALL = {}

        BuildConfiguration(
            "root",
            self.config,
            menu.setdefault("layers", []),
            menu.setdefault("local.conf", []),
            None,
            None,
        )

        for name, build in menu["builds"].items():
            BuildConfiguration(
                name,
                self.config,
                build.setdefault("layers", []),
                build.setdefault("local.conf", []),
                build.setdefault("target", None),
                build.setdefault("inherit", ["root"]),
            )

        resolve_parents()

        build_config = BuildConfiguration.ALL[build_name]

        BuildConfiguration.ALL = backup

        return build_config

    def get_sources_from_build_layers(self, menu, layers):
        """
        Returns a simplistic key/value entry ('source-name: revision') of the
        sources from the layers used by the build.
        """
        layers_dir = list(dict.fromkeys([p.split("/")[0] for p in layers]))
        sources = {}

        for source in menu["sources"]:
            key = os.path.basename(self.local_dir_from_source(source)[0])
            value = source["rev"]
            if key in layers_dir:
                sources[key] = value

        return sources

    @staticmethod
    def load_and_validate_menu(menu_file, schema):
        with open(menu_file, encoding="utf-8") as file:
            try:
                menu = pyjson5.load(file)
            except Exception as e:
                fatal_error("menu load error:", e)

            try:
                jsonschema.validate(menu, schema)
            except Exception as e:
                fatal_error(f"menu file {menu_file} validation failed:", e)

        debug(f"menu file {menu_file} validation passed")
        return menu

    def log(self, build_name, menu_from_file, menu_to_file, history, log_format):
        """
        Generates a log of the build sources revision changes between two menu file
        version.
        """

        schema_file = (
            importlib.resources.files("cooker")
            .joinpath("cooker-menu-schema.json")
            .read_text()
        )
        schema = pyjson5.loads(schema_file)
        menu_from = self.load_and_validate_menu(menu_from_file, schema)
        menu_to = self.menu

        if build_name not in menu_from["builds"] or build_name not in menu_to["builds"]:
            fatal_error(f"build `{build_name}` does not exist in the menu file")

        # Generates a BuildConfiguration class for the menu since the build layers
        # can change between menu version. If 'menu to' is omitted, use the
        # current up-to-date BuildConfiguration class.

        build_config_from = self.generate_build_config_from_menu(menu_from, build_name)
        build_config_to = BuildConfiguration.ALL[build_name]

        if menu_to_file is not None:
            menu_to = self.load_and_validate_menu(menu_to_file, schema)
            build_config_to = self.generate_build_config_from_menu(menu_to, build_name)

        # Gets the sources used by the build from the list of layers.

        sources_from = self.get_sources_from_build_layers(
            menu_from, build_config_from.layers()
        )
        sources_to = self.get_sources_from_build_layers(
            menu_to, build_config_to.layers()
        )

        debug(f"sources `from` menu: {sources_from}")
        debug(f"sources `to` menu: {sources_to}")

        # Filters the changes from sources. Local directory basename of the source
        # as key, source revision as value.

        changes = {}
        changes["added"] = {
            s: sources_to[s] for s in sources_to if s not in sources_from
        }
        changes["modified"] = {
            s: {"from": sources_from[s], "to": sources_to[s]}
            for s in sources_to
            if s in sources_from and sources_to[s] != sources_from[s]
        }
        changes["deleted"] = {
            s: sources_from[s] for s in sources_from if s not in sources_to
        }

        # Append the git commit history for the filtered modified sources.

        if history is not None:
            for source, data in changes["modified"].items():
                if source in history and CookerCall.os.directory_exists(
                    self.config.layer_dir(source)
                ):
                    complete = CookerCall.os.subprocess_run(
                        [
                            "git",
                            "log",
                            "{}..{}".format(data["from"], data["to"]),
                            "--oneline",
                            "--abbrev-commit",
                        ],
                        self.config.layer_dir(source),
                    )
                    if complete.returncode != 0:
                        warn(f"unable to get the git history of the source {source}")
                        debug(complete.stderr.decode("utf-8", errors="replace"))
                        continue
                    data["history"] = complete.stdout.decode(
                        "utf-8", errors="replace"
                    ).splitlines()

        # Prints the formatted log output from the changes dict.
        log: LogFormat
        if log_format in {"md", "markdown"}:
            log = LogMarkdownFormat(changes)
        else:
            log = LogTextFormat(changes)

        log.generate()
        log.display()

    def generate(self):
        info("Generating dirs for all build-configurations")

        self.read_local_conf_version()

        for build in BuildConfiguration.ALL.values():
            if build.buildable():
                self.run_hooks("pre-generate", build)
                self.prepare_build_directory(build)
                self.run_hooks("post-generate", build)

    def generate_distro_base_dir_path(self):
        """
        This method generates the full path to the distro base directory
        """
        return os.path.join(self.config.layer_dir(), self.distro.BASE_DIRECTORY)

    def get_template_conf_path(self):
        """
        This method returns the relative path to the directory containing the
        local.conf.sample file
        """
        for template_conf in self.distro.TEMPLATE_CONF:
            full_path = os.path.join(
                self.generate_distro_base_dir_path(), template_conf, "local.conf.sample"
            )
            if os.path.exists(full_path):
                return template_conf
        return

    def get_template_conf_full_path(self):
        """
        This method returns the full path to the directory containing the
        local.conf.sample file
        """
        template_conf_path = self.get_template_conf_path()
        if template_conf_path is None:
            # Raises an Error when we don't find the local.conf.sample in template conf
            # dir
            raise FileNotFoundError(
                "Can't find local.conf.sample file in any of the following folders:"
                + f" {' '.join(self.distro.TEMPLATE_CONF)}"
            )
        else:
            full_path = os.path.join(
                self.generate_distro_base_dir_path(),
                template_conf_path,
                "local.conf.sample",
            )
            return full_path
        return

    def read_local_conf_version(self):
        self.local_conf_version = str(self.distro.DEFAULT_CONF_VERSION)

        try:
            with open(self.get_template_conf_full_path(), encoding="utf-8") as file:
                for line in file:
                    if not line.lstrip().startswith("CONF_VERSION"):
                        continue

                    match = re.search(r"\d+", line)

                    if match is not None:
                        self.local_conf_version = match.group(0)

                    break
        except (
            FileNotFoundError,
            PermissionError,
            IsADirectoryError,
            AttributeError,
            re.error,
        ):
            pass

    def read_bitbake_version(self):
        self.bitbake_major_version = int(self.distro.DEFAULT_BITBAKE_MAJOR_VERSION)
        try:
            file = open(
                self.config.layer_dir()
                + self.distro.BASE_DIRECTORY
                + "/"
                + self.distro.BITBAKE_INIT_FILE,
                encoding="utf-8",
            )
            for line in file:
                if "__version__" in line:
                    self.bitbake_major_version = int(
                        line.split("=")[1].strip(' "').split(".")[0]
                    )
                    return
        except (
            FileNotFoundError,
            PermissionError,
            IsADirectoryError,
            IndexError,
            ValueError,
        ):
            pass

    def prepare_build_directory(self, build):
        debug("Preparing directory:", build.dir())

        CookerCall.os.create_directory(build.dir())

        conf_path = os.path.join(build.dir(), "conf")
        CookerCall.os.create_directory(conf_path)
        dl_dir = "${TOPDIR}/" + os.path.relpath(self.config.dl_dir(), build.dir())

        sstate_dir = "${TOPDIR}/" + os.path.relpath(
            self.config.sstate_dir(), build.dir()
        )
        layer_dir = os.path.join(
            "${TOPDIR}", os.path.relpath(self.config.layer_dir(), build.dir())
        )

        self.read_bitbake_version()
        halt_verb = "HALT"
        if self.bitbake_major_version < BITBAKE_VERSION_MINIMUM:
            halt_verb = "ABORT"

        file = CookerCall.os.file_open(os.path.join(conf_path, "local.conf"))

        CookerCall.os.file_write(
            file, "# DO NOT EDIT! - This file is automatically created by cooker.\n\n"
        )
        CookerCall.os.file_write(file, f'COOKER_LAYER_DIR = "{layer_dir}"')
        CookerCall.os.file_write(file, f'DL_DIR = "{dl_dir}"')
        CookerCall.os.file_write(file, f'SSTATE_DIR = "{sstate_dir}"')
        CookerCall.os.file_write(file, f'COOKER_BUILD_NAME = "{build.name()}"')
        for line in build.local_conf():
            CookerCall.os.file_write(file, line)
        CookerCall.os.file_write(file, f'DISTRO ?= "{self.distro.DISTRO_NAME}"')
        CookerCall.os.file_write(
            file, f'PACKAGE_CLASSES ?= "{self.distro.PACKAGE_FORMAT}"'
        )
        CookerCall.os.file_write(file, 'BB_DISKMON_DIRS ??= "\\')
        CookerCall.os.file_write(file, "\tSTOPTASKS,${TMPDIR},1G,100K \\")
        CookerCall.os.file_write(file, "\tSTOPTASKS,${DL_DIR},1G,100K \\")
        CookerCall.os.file_write(file, "\tSTOPTASKS,${SSTATE_DIR},1G,100K \\")
        CookerCall.os.file_write(file, "\tSTOPTASKS,/tmp,100M,100K \\")
        CookerCall.os.file_write(file, f"\t{halt_verb},${{TMPDIR}},100M,1K \\")
        CookerCall.os.file_write(file, f"\t{halt_verb},${{DL_DIR}},100M,1K \\")
        CookerCall.os.file_write(file, f"\t{halt_verb},${{SSTATE_DIR}},100M,1K \\")
        CookerCall.os.file_write(file, f'\t{halt_verb},/tmp,10M,1K"')
        CookerCall.os.file_write(file, f'CONF_VERSION ?= "{self.local_conf_version}"')
        CookerCall.os.file_close(file)

        file = CookerCall.os.file_open(os.path.join(conf_path, "bblayers.conf"))
        CookerCall.os.file_write(
            file, "# DO NOT EDIT! - This file is automatically created by cooker.\n\n"
        )
        CookerCall.os.file_write(
            file,
            f'{self.distro.LAYER_CONF_NAME} = "{self.distro.LAYER_CONF_VERSION}"',
        )
        CookerCall.os.file_write(file, 'BBPATH = "${TOPDIR}"')
        CookerCall.os.file_write(file, 'BBFILES ?= ""')
        CookerCall.os.file_write(file, 'BBLAYERS ?= " \\')
        for layer in build.layers():
            layer_path = os.path.relpath(self.config.layer_dir(layer), build.dir())
            CookerCall.os.file_write(file, f"    ${{TOPDIR}}/{layer_path} \\")
        CookerCall.os.file_write(file, '"\n')
        CookerCall.os.file_close(file)

        file = CookerCall.os.file_open(os.path.join(conf_path, "templateconf.cfg"))
        CookerCall.os.file_write(file, f"{self.get_template_conf_path()}\n")
        CookerCall.os.file_close(file)

    # ruff: noqa: C901 PLR0912
    def show(self, builds, layers, conf, tree, build_arg, sources):
        # show source dirs
        if sources:
            for source in self.menu["sources"]:
                local_dir, remote_url = self.local_dir_from_source(source)
                info("source URL:", remote_url)
                info("  locally: ", local_dir)

        # check if selected builds exist
        for build in builds:
            if build not in BuildConfiguration.ALL:
                fatal_error(
                    f'cannot show infos about build "{build}" as it does not exists.'
                )

        # empty given builds - use all existing ones
        if not builds:
            builds = BuildConfiguration.ALL.keys()

        # print information per build
        for build_name in sorted(builds):
            build = BuildConfiguration.ALL[build_name]

            if build.targets():
                build_info = " (bakes {})".format(", ".join(build.targets()))
            else:
                build_info = ""

            info(f"build: {build.name()}{build_info}")

            if layers:
                info(" used layers")
                for layer in build.layers():
                    info(f"  - {layer} ({self.config.layer_dir(layer)})")

            if conf:
                info(" local.conf entries")
                for entry in build.local_conf():
                    info(f"  - {entry}")

            if build_arg:
                if build.targets():
                    info(
                        "  .",
                        os.path.relpath(
                            self.config.layer_dir(
                                self.distro.BASE_DIRECTORY
                                + "/"
                                + self.distro.BUILD_SCRIPT
                            ),
                            os.getcwd(),
                        ),
                        os.path.relpath(build.dir(), os.getcwd()),
                    )
                else:
                    info("build", build.name(), "has no target")

            if tree and build.ancestors_:
                info("builds ancestors:", [n.name() for n in build.ancestors_])

    @staticmethod
    def timestamp():
        return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    def effective_menu_digest(self):
        menu = json.dumps(
            self.menu, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(menu).hexdigest()

    def source_provenance_uri(self, source, local_dir):
        provenance_uri = source.get("provenance-uri")
        if provenance_uri:
            if not urlparse(provenance_uri).scheme:
                fatal_error("provenance-uri must be an absolute URI")
            return provenance_uri

        source_id = Path(source.get("dir", local_dir)).name
        source_url = source.get("url", "")
        if "://" not in source_url and ":" in source_url:
            host_path = source_url.rsplit("@", 1)[-1]
            host, path = host_path.split(":", 1)
            return f"git+ssh://{host}/{path}"

        parsed = urlparse(source_url)
        if parsed.scheme == "file":
            return "urn:yocto-cooker:source:" + quote(source_id, safe="")
        if parsed.scheme:
            netloc = parsed.netloc.rsplit("@", 1)[-1]
            public_url = parsed._replace(netloc=netloc, query="", fragment="").geturl()
            return "git+" + public_url
        return "urn:yocto-cooker:source:" + quote(source_id, safe="")

    def source_dependencies(self):
        dependencies = []
        for source in self.menu.get("sources", []):
            local_dir, _ = self.local_dir_from_source(source)
            if not os.path.isdir(local_dir):
                fatal_error(f"source directory {local_dir} is missing")

            revision = CookerCall.os.subprocess_run(
                ["git", "rev-parse", "HEAD"], local_dir
            )
            if revision.returncode != 0:
                fatal_error(f"source directory {local_dir} is not a Git repository")

            status = CookerCall.os.subprocess_run(
                ["git", "status", "--porcelain", "--untracked-files=all"],
                local_dir,
            )
            if status.returncode != 0:
                fatal_error(f"Unable to inspect source directory {local_dir}")
            if status.stdout.strip():
                fatal_error(
                    f"Cannot attest a build with modified source directory {local_dir}"
                )

            source_id = Path(source.get("dir", local_dir)).name
            dependencies.append(
                {
                    "uri": self.source_provenance_uri(source, local_dir),
                    "name": source_id,
                    "digest": {"gitCommit": revision.stdout.decode("utf-8").strip()},
                }
            )
        return dependencies

    def build_record_path(self, build):
        return Path(build.dir()) / ".cooker-build.json"

    def create_build_record(self, build, options, started_on):
        menu_digest = self.effective_menu_digest()
        dependencies = [
            {
                "uri": "urn:yocto-cooker:effective-menu",
                "name": "effective-menu",
                "digest": {"sha256": menu_digest},
            }
        ]
        dependencies.extend(self.source_dependencies())
        return {
            "version": 1,
            "menuDigest": menu_digest,
            "externalParameters": {
                "buildName": build.name(),
                "targets": build.targets(),
                "layers": build.layers(),
                **options,
            },
            "resolvedDependencies": dependencies,
            "metadata": {
                "invocationId": str(uuid.uuid4()),
                "startedOn": started_on,
            },
        }

    def save_build_record(self, build, record):
        path = self.build_record_path(build)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = path.with_suffix(".json.tmp")
        with temporary_path.open("w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary_path, path)

    def attestation_config_for_build(self, build):
        build_menu = self.menu.get("builds", {}).get(build.name(), {})
        return build_menu.get("attest", self.menu.get("attest"))

    def build(self, builds, sdk, keepgoing, download):
        debug("Building build-configurations")

        for build in self.get_buildable_builds(builds):
            attestation_config = self.attestation_config_for_build(build)
            attestation_enabled = bool(attestation_config) and not download
            build_record = None
            started_on = self.timestamp()
            if attestation_enabled and not isinstance(CookerCall.os, DryRunOsCalls):
                self.build_record_path(build).unlink(missing_ok=True)

            self.run_hooks("pre-build", build)
            if attestation_enabled and not isinstance(CookerCall.os, DryRunOsCalls):
                build_record = self.create_build_record(
                    build,
                    {
                        "sdk": sdk,
                        "download": download,
                        "keepgoing": keepgoing,
                    },
                    started_on,
                )

            self.build_targets(build, sdk, keepgoing, download)
            self.run_hooks("post-build", build)

            if build_record is not None:
                if build_record["resolvedDependencies"][1:] != (
                    self.source_dependencies()
                ):
                    fatal_error("source repositories changed during the build")
                build_record["subjects"] = self.resolve_attestation_subjects(
                    build, attestation_config["subjects"]
                )
                build_record["metadata"]["finishedOn"] = self.timestamp()
                self.save_build_record(build, build_record)

    @staticmethod
    def _safe_relative_path(value, description):
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            fatal_error(
                f"{description} must be relative and stay within the build directory"
            )
        return path

    def resolve_attestation_subjects(self, build, selectors):
        build_dir = Path(build.dir()).resolve()
        subjects = []
        names = set()
        for selector in selectors:
            name = selector["name"]
            if name in names:
                fatal_error(f"duplicate attestation subject name {name}")
            names.add(name)

            pattern = self._safe_relative_path(
                selector["path"], f"path for attestation subject {name}"
            )
            matches = sorted(glob.glob(str(build_dir / pattern), recursive=True))
            files = set()
            for match in matches:
                path = Path(match).resolve()
                if os.path.commonpath([str(build_dir), str(path)]) != str(build_dir):
                    fatal_error(
                        f"attestation subject {match} resolves outside "
                        "the build directory"
                    )
                if path.is_file():
                    files.add(path)
            if len(files) != 1:
                fatal_error(
                    f"attestation subject {name} must match exactly one file; "
                    f"found {len(files)}"
                )

            with next(iter(files)).open("rb") as handle:
                digest = file_digest(handle, "sha256").hexdigest()
            subjects.append(
                {
                    "name": name,
                    "digest": {"sha256": digest},
                }
            )
        return subjects

    def attest(self, builds):
        selected_builds = self.get_buildable_builds(builds)
        builds_with_attestation = []
        for build in selected_builds:
            attest_config = self.attestation_config_for_build(build)
            if not attest_config:
                if builds:
                    fatal_error(f"build {build.name()} has no 'attest' section")
                continue
            builds_with_attestation.append((build, attest_config))

        if not builds_with_attestation:
            fatal_error("attest needs an 'attest' section in the menu or on a build")

        for build, attest_config in builds_with_attestation:
            if isinstance(CookerCall.os, DryRunOsCalls):
                self.run_hooks("pre-attest", build)
                info(f"Would generate SLSA provenance for build {build.name()}")
                output_dir = self._safe_relative_path(
                    attest_config.get("output-dir", "attestations"),
                    "attestation output-dir",
                )
                expected_file = (
                    Path(build.dir()) / output_dir / "attestation-DRY-RUN.json"
                )
                self.run_hooks(
                    "post-attest",
                    build,
                    {"ATTESTATION_FILE": str(expected_file)},
                )
                continue

            record_path = self.build_record_path(build)
            if not record_path.is_file():
                fatal_error(
                    f"No successful build record found for {build.name()}; "
                    "run 'cooker build' first"
                )
            with record_path.open(encoding="utf-8") as handle:
                try:
                    record = json.load(handle)
                except (OSError, json.JSONDecodeError) as error:
                    fatal_error(
                        f"Unable to read build record for {build.name()}: {error}"
                    )
            if record.get("menuDigest") != self.effective_menu_digest():
                fatal_error(
                    f"The menu for build {build.name()} changed after the build"
                )

            self.run_hooks("pre-attest", build)
            subjects = self.resolve_attestation_subjects(
                build, attest_config["subjects"]
            )
            if subjects != record.get("subjects"):
                fatal_error(
                    f"attestation subjects for build {build.name()} "
                    "changed after the build"
                )
            provenance = {
                "_type": IN_TOTO_STATEMENT_TYPE,
                "subject": subjects,
                "predicateType": SLSA_PROVENANCE_PREDICATE,
                "predicate": {
                    "buildDefinition": {
                        "buildType": SLSA_BUILD_TYPE,
                        "externalParameters": record["externalParameters"],
                        "resolvedDependencies": record["resolvedDependencies"],
                    },
                    "runDetails": {
                        "builder": {
                            "id": "urn:yocto-cooker:local-cli",
                            "version": {"cooker": __version__},
                        },
                        "metadata": record["metadata"],
                        "byproducts": [],
                    },
                },
            }

            output_dir = self._safe_relative_path(
                attest_config.get("output-dir", "attestations"),
                "attestation output-dir",
            )
            build_dir = Path(build.dir()).resolve()
            output_dir = (build_dir / output_dir).resolve()
            if os.path.commonpath([str(build_dir), str(output_dir)]) != str(build_dir):
                fatal_error(
                    "attestation output-dir resolves outside the build directory"
                )
            output_dir.mkdir(parents=True, exist_ok=True)
            output_path = output_dir / f"attestation-{uuid.uuid4()}.json"
            temporary_path = output_path.with_suffix(".json.tmp")
            with temporary_path.open("w", encoding="utf-8") as handle:
                json.dump(provenance, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            os.replace(temporary_path, output_path)
            info(f"SLSA provenance written to {output_path}")
            self.run_hooks(
                "post-attest",
                build,
                {"ATTESTATION_FILE": str(output_path)},
            )

    def build_targets(self, build, sdk, keepgoing, download):
        for target in build.targets():
            try:
                info(f"Building {build.name()} ({target})")
                bb_task = ""

                if keepgoing:
                    bb_task = "-k"

                if download:
                    bb_task += " --runall=fetch"

                self.run_bitbake(build, bb_task, target)
                if sdk:
                    self.run_bitbake(build, "-c populate_sdk", target)

            except Exception as e:
                fatal_error("build for", build.name(), "failed", e)

    def clean(self, recipe, builds):
        debug(f"cleaning {recipe}")

        for build in self.get_buildable_builds(builds):
            self.clean_build_config(recipe, build)

    def clean_build_config(self, recipe, build):
        try:
            info(f"Clean {recipe} for {build.name()}")
            self.run_bitbake(build, "-c cleansstate", recipe)
        except Exception as e:
            fatal_error("clean for", build.name(), "failed", e)

    @staticmethod
    def get_buildable_builds(builds: list[str]):
        """gets buildable build-objects from a build-name-list or all of them if list
        is empty."""

        if builds:
            buildables = []
            for build in builds:
                if build not in BuildConfiguration.ALL:
                    fatal_error("undefined build:", build)

                if not BuildConfiguration.ALL[build].targets():
                    fatal_error("build", build, "is not buildable")

                buildables += [BuildConfiguration.ALL[build]]
            return buildables
        else:  # use all builds which have targets
            return [x for x in BuildConfiguration.ALL.values() if x.buildable()]

    def run_bitbake(self, build_config, bb_task, bb_target):
        directory = build_config.dir()

        init_script = self.config.layer_dir(
            self.distro.BASE_DIRECTORY + "/" + self.distro.BUILD_SCRIPT
        )
        if not CookerCall.os.file_exists(init_script):
            fatal_error("init-script", init_script, "not found")

        command_line = f". {init_script} {directory} && bitbake {bb_task} {bb_target}"

        complete = CookerCall.os.subprocess_run(
            ["env", "bash", "-c", command_line], None, capture_output=False
        )
        if complete.returncode != 0:
            fatal_error(f"Execution of {command_line} failed.")

    def shell(self, build_names: list[str], cmd: list[str]):
        build_dir = self.get_buildable_builds(build_names)[0].dir()
        init_script = self.config.layer_dir(
            self.distro.BASE_DIRECTORY + "/" + self.distro.BUILD_SCRIPT
        )
        base_dir = self.config.layer_dir(self.distro.BASE_DIRECTORY)
        shell = os.environ.get("SHELL", "/bin/bash")

        if len(cmd) >= 1:
            str_cmd = shlex.join(cmd)
            debug(
                f'running "{str_cmd}" in poky-initialized '
                f"shell {build_dir} {init_script} {shell}"
            )
            full_command_line = (
                f"set {build_dir}; . {init_script} {build_dir} > "
                f"/dev/null || exit 1; {str_cmd}"
            )
            if not CookerCall.os.subprocess_run(
                [shell, "-c", full_command_line], base_dir, capture_output=False
            ):
                fatal_error(f"Execution of {full_command_line} failed.")
        else:
            debug(
                f"running interactive, poky-initialized shell {build_dir} "
                f"{init_script} {shell}"
            )

            if not CookerCall.os.replace_process(
                shell,
                [
                    shell,
                    "-c",
                    f"cd {base_dir}; set {build_dir}; . {init_script} {build_dir}; "
                    f"{shell}",
                ],
            ):
                fatal_error(
                    f"could not run interactive shell for {build_names[0]} with {shell}"
                )

    def update_override_distro(self):
        """update distro values from menu file if exists"""
        override_distro = self.menu.get("override_distro", {})
        if override_distro:
            self.distro.BASE_DIRECTORY = override_distro.get(
                "base_directory", self.distro.BASE_DIRECTORY
            )
            self.distro.BUILD_SCRIPT = override_distro.get(
                "build_script", self.distro.BUILD_SCRIPT
            )
            # Template conf must be a tuple
            self.distro.TEMPLATE_CONF = (
                override_distro.get("template_conf", self.distro.TEMPLATE_CONF),
            )


class CookerCall:
    """
    CookerCall represents a call of the cooker-tool, handles all arguments, opens the
    config-file, loads the menu, checks the menu and calls the appropriate low-level
    commands
    """

    DEBUG = False
    WARNING = True
    VERBOSE = False

    os: OsCallsBase = OsCalls()

    # ruff: noqa: C901 PLR0915 PLR0914
    def __init__(self):
        parser = argparse.ArgumentParser(prog="cooker")

        parser.add_argument(
            "--debug", action="store_true", help="activate debug printing"
        )
        parser.add_argument("--version", action="store_true", help="cooker version")
        parser.add_argument(
            "-v",
            "--verbose",
            action="store_true",
            help="activate verbose printing (of called subcommands)",
        )
        parser.add_argument(
            "-n",
            "--dry-run",
            action="store_true",
            help="print what would have been done (without doing anything)",
        )

        # parsing subcommand's arguments
        subparsers = parser.add_subparsers(
            help="subcommands of Cooker", dest="sub-command"
        )

        # `cook` command (`init` + `update` + `generate`)
        cook_parser = subparsers.add_parser(
            "cook", help="prepare the directories and cook the menu"
        )
        cook_parser.add_argument(
            "-d",
            "--download",
            action="store_true",
            help="download all sources needed for offline-build",
        )
        cook_parser.add_argument(
            "-i",
            "--immutable",
            action="store_true",
            help="work on immutable copies of the provided menu files",
        )
        cook_parser.add_argument(
            "-k",
            "--keepgoing",
            action="store_true",
            help="Continue as much as possible after an error",
        )
        cook_parser.add_argument(
            "-s", "--sdk", action="store_true", help="build also the SDK"
        )
        cook_parser.add_argument(
            "-m",
            "--menu",
            dest="additional_menus",
            help="filename of the JSON menu",
            type=Path,
            action="append",
            nargs=1,
        )
        cook_parser.add_argument(
            "menu",
            help="filename of the base JSON menu",
            type=Path,
            nargs=1,
        )
        cook_parser.add_argument(
            "builds", help="build-configuration to build", nargs="*"
        )
        cook_parser.set_defaults(func=self.cook)

        # `init` command
        init_parser = subparsers.add_parser("init", help="initialize the project-dir")
        init_parser.add_argument(
            "-f",
            "--force",
            help="re-init an existing project",
            default=False,
            action="store_true",
        )
        init_parser.add_argument(
            "-i",
            "--immutable",
            action="store_true",
            help="work on immutable copies of the provided menu files",
        )
        init_parser.add_argument(
            "-l", "--layer-dir", help="path where layers will saved/cloned"
        )
        init_parser.add_argument(
            "-b", "--build-dir", help="path where the build-directories will be placed"
        )
        init_parser.add_argument(
            "-d", "--dl-dir", help="path where yocto-fetched-repositories will be saved"
        )
        init_parser.add_argument(
            "-s", "--sstate-dir", help="path where shared state cached will be saved"
        )
        init_parser.add_argument(
            "-m",
            "--menu",
            dest="additional_menus",
            help="filename of the JSON menu",
            type=Path,
            action="append",
            nargs=1,
        )
        init_parser.add_argument(
            "menu",
            help="filename of the base JSON menu",
            type=Path,
            nargs=1,
        )
        init_parser.set_defaults(func=self.init)

        # `update` command
        update_parser = subparsers.add_parser("update", help="update source layers")
        update_parser.set_defaults(func=self.update)

        # `diff` command
        diff_parser = subparsers.add_parser(
            "diff", help="show current revision differences of all sources"
        )
        diff_parser.set_defaults(func=self.diff)

        # `log` command
        log_parser = subparsers.add_parser(
            "log",
            help="prints the changes of the build sources between two menu versions",
        )
        log_parser.add_argument("build", help="build for the log", nargs=1)
        log_parser.add_argument(
            "menu_from", help="previous menu file version", nargs=1, default=None
        )
        log_parser.add_argument(
            "menu_to",
            help="menu file to compare (default: current menu file)",
            nargs="?",
            default=None,
        )
        log_parser.add_argument(
            "-H",
            "--history",
            help="list of layers to be detailed with the commit history",
            nargs="*",
        )
        log_parser.add_argument(
            "-o",
            "--format",
            help="ouput log format: text, markdown, md (default: text)",
        )
        log_parser.set_defaults(func=self.log)

        # `generate` command
        generate_parser = subparsers.add_parser(
            "generate", help="generate build-configuration"
        )
        generate_parser.set_defaults(func=self.generate)

        # `attest` command
        attest_parser = subparsers.add_parser(
            "attest", help="generate SLSA provenance for previously built images"
        )
        attest_parser.add_argument(
            "builds", help="build-configurations to attest", nargs="*"
        )
        attest_parser.set_defaults(func=self.attest)

        # `show` command
        show = subparsers.add_parser("show", help="show builds and targets information")
        show.add_argument(
            "-a",
            "--all",
            help="show all information about the build-configurations",
            action="store_true",
            default=False,
        )
        show.add_argument(
            "-b",
            "--build",
            help="show poky-command-line to enter the build-dir and initialize the"
            + " environment",
            action="store_true",
            default=False,
        )
        show.add_argument(
            "-c",
            "--conf",
            help="list local.conf-entries per build-configuration",
            action="store_true",
            default=False,
        )
        show.add_argument(
            "-l",
            "--layers",
            help="list layers per build-configuration",
            action="store_true",
            default=False,
        )
        show.add_argument(
            "-t",
            "--tree",
            help="list all build-configurations as a parent-child-tree",
            action="store_true",
            default=False,
        )
        show.add_argument(
            "-s",
            "--sources",
            help="list all sources local and remote directories",
            action="store_true",
            default=False,
        )
        show.add_argument(
            "builds", help="show information of the given builds", nargs="*"
        )
        show.set_defaults(func=self.show)

        # `build` command
        build_parser = subparsers.add_parser(
            "build", help="build one or more configurations"
        )
        build_parser.add_argument(
            "-d",
            "--download",
            action="store_true",
            help="download all sources needed for offline-build",
        )
        build_parser.add_argument(
            "-k",
            "--keepgoing",
            action="store_true",
            help="Continue as much as possible after an error",
        )
        build_parser.add_argument(
            "-s", "--sdk", action="store_true", help="build also the SDK"
        )
        build_parser.add_argument(
            "builds", help="build-configuration to build", nargs="*"
        )
        build_parser.set_defaults(func=self.build)

        # `shell` command
        shell_parser = subparsers.add_parser(
            "shell", help="run an interactive shell ($SHELL) for the given build"
        )
        shell_parser.add_argument("build", help="build-configuration to use", nargs=1)
        shell_parser.add_argument(
            "cmd",
            help="execute a command in a poky-initialized shell."
            + ' Commands with arguments starting with "-" needs to be after "--".'
            + " Example: cooker shell <cooker-build> -- bitbake -c cve_check"
            + " <package-name>",
            nargs="*",
        )
        shell_parser.set_defaults(func=self.shell)

        # `clean` command
        clean_parser = subparsers.add_parser(
            "clean", help="clean a previously build recipe"
        )
        clean_parser.add_argument("recipe", help="bitbake recipe to clean", nargs=1)
        clean_parser.add_argument(
            "builds", help="build-configurations concerned", nargs="*"
        )
        clean_parser.set_defaults(func=self.clean)

        self.clargs = parser.parse_args()

        CookerCall.DEBUG = self.clargs.debug
        CookerCall.VERBOSE = self.clargs.verbose

        if self.clargs.version:
            info(__version__)
            sys.exit(0)

        if self.clargs.dry_run:
            CookerCall.os = DryRunOsCalls()

        # find and initialize config
        self.config = Config()

        debug("Project root", self.config.project_root())

        if self.config.empty():
            debug("empty config")
        else:
            debug("config present")

        # figure out which menu-file to use
        menu_file: Path | None = None
        additional_menus: list[Path] = list()
        if (
            "menu" in self.clargs and self.clargs.menu is not None
        ):  # menu-file from the cmdline has priority
            menu_file = self._copy_to_cache_if_pseudofile(self.clargs.menu[0])
            if (
                "additional_menus" in self.clargs
                and self.clargs.additional_menus is not None
            ):
                for additional_menu in self.clargs.additional_menus:
                    additional_menus.append(
                        self._copy_to_cache_if_pseudofile(additional_menu[0])
                    )
        elif not self.config.empty():  # or the one from the config-file
            try:
                menu_file = Path(self.config.menu())
                for additional_menu in self.config.additional_menus():
                    print(additional_menu)
                    additional_menus.append(Path(additional_menu))
            except Exception as e:
                fatal_error("menu load error", e)

        self.menu = dict()
        self.additional_menus = list()
        if menu_file:
            try:
                with menu_file.open(encoding="utf-8") as handle:
                    self.menu = pyjson5.load(handle)
            except Exception as e:
                fatal_error("menu load error:", e)

            try:
                if additional_menus is not None:
                    for menu_file in additional_menus:
                        with menu_file.open(encoding="utf-8") as handle:
                            additional_menu = pyjson5.load(handle)
                        self.additional_menus.append(menu_file)
                        self.menu = merge_dicts(self.menu, additional_menu)
                        pass
            except Exception as e:
                fatal_error("menu load error:", e)
            schema_file = (
                importlib.resources.files("cooker")
                .joinpath("cooker-menu-schema.json")
                .read_text()
            )
            schema = pyjson5.loads(schema_file)

            try:
                jsonschema.validate(self.menu, schema)
            except Exception as e:
                fatal_error("menu file validation failed:", e)

            debug("menu file validation passed")
            debug("---start-menu-dump---")
            debug(json.dumps(self.menu, indent=2))
            debug("---end-menu-dump---")
            # create build-configurations and resolve parents

            # the main config is root containing the menu's layers and
            # local.conf-fields

            BuildConfiguration(
                "root",
                self.config,
                self.menu.setdefault("layers", []),
                self.menu.setdefault("local.conf", []),
                None,
                None,
            )

            for name, build in self.menu["builds"].items():
                BuildConfiguration(
                    name,
                    self.config,
                    build.setdefault("layers", []),
                    build.setdefault("local.conf", []),
                    build.setdefault("target", None),
                    build.setdefault("inherit", ["root"]),
                )

            resolve_parents()

        self.commands = CookerCommands(self.config, self.menu)

        if "func" in self.clargs:
            self.clargs.func()  # call function of selected command
        else:
            parser.print_usage(file=sys.stderr)
            sys.exit(1)

        sys.exit(0)

    def _copy_to_cache_if_pseudofile(self, potential_pseudo_file: Path):
        """Transparently return a regular file.

        In case the provided file is a pseudo file, cache a copy and return its path.
        """
        if potential_pseudo_file.is_fifo():
            return self.config.create_immutable_copy(potential_pseudo_file)
        return potential_pseudo_file

    def init(self):
        """function use by command-line-arg-parser as entry point for the 'init'"""
        if not self.clargs.force and not self.config.empty():
            fatal_error(
                "Project in", self.config.project_root(), "has already been initialized"
            )

        self.commands.init(
            str(self._copy_to_cache_if_pseudofile(self.clargs.menu[0])),
            self.clargs.layer_dir,
            self.clargs.build_dir,
            self.clargs.dl_dir,
            self.clargs.sstate_dir,
            additional_menus=self.additional_menus,
            immutable=self.clargs.immutable,
        )

    def update(self):
        """entry point for 'update'"""
        if not self.menu:
            fatal_error("update needs a menu")

        self.commands.update()

    def diff(self):
        if not self.menu:
            fatal_error("diff needs a menu")

        self.commands.diff()

    def log(self):
        self.commands.log(
            self.clargs.build[0],
            self.clargs.menu_from[0],
            self.clargs.menu_to,
            self.clargs.history,
            self.clargs.format,
        )

    def cook(self):
        self.commands.init(
            str(self.clargs.menu[0]),
            additional_menus=self.additional_menus,
            immutable=self.clargs.immutable,
        )
        self.commands.update()
        self.commands.generate()
        self.commands.build(
            self.clargs.builds,
            self.clargs.sdk,
            self.clargs.keepgoing,
            self.clargs.download,
        )
        if not self.clargs.download:
            builds_to_attest = [
                build.name()
                for build in self.commands.get_buildable_builds(self.clargs.builds)
                if self.commands.attestation_config_for_build(build)
            ]
            if builds_to_attest:
                self.commands.attest(builds_to_attest)

    def generate(self):
        if not self.menu:
            fatal_error("generate needs a menu")

        self.commands.generate()

    def attest(self):
        if not self.menu:
            fatal_error("attest needs a menu")
        self.commands.attest(self.clargs.builds)

    def show(self):
        if not self.menu:
            fatal_error("show command needs a menu")

        self.commands.show(
            self.clargs.builds,
            self.clargs.layers or self.clargs.all,
            self.clargs.conf or self.clargs.all,
            self.clargs.tree or self.clargs.all,
            self.clargs.build or self.clargs.all,
            self.clargs.sources or self.clargs.all,
        )

    def build(self):
        if not self.menu:
            fatal_error("build needs a menu")
        debug(self.menu)
        self.commands.build(
            self.clargs.builds,
            self.clargs.sdk,
            self.clargs.keepgoing,
            self.clargs.download,
        )

    def shell(self):
        if not self.menu:
            fatal_error("shell needs a menu")

        self.commands.shell(self.clargs.build, self.clargs.cmd)

    def clean(self):
        if not self.menu:
            fatal_error("clean needs a menu")

        self.commands.clean(self.clargs.recipe[0], self.clargs.builds)


def main():
    CookerCall()
