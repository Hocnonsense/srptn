import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl
import streamlit as st
import yaml
from snakedeploy.exceptions import UserError

from ...dag_tracker import DAGTracker
from ...tmux import TmuxSessionManager
from ...utils.table_utils import load_data_table, save_data_table
from ...utils.snakedeploy import Version
from ...utils.yaml_utils import dump_yaml, load_yaml
from .. import Address, DataStore, Entity, FileType
from ..entities.dataset import Dataset
from ..workspace import Workspace
from .workflow import DEFAULT_TARGET_FILE

if TYPE_CHECKING:
    from ...access.store import AccessStore
    from ...accounts.policy import Actor
    from ...utils.snakedeploy import CachedWorkflowManager

NEW_TARGETS_FILE = "new_targets.txt"


def _read_targets(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


def _write_targets(path: Path, targets):
    path.parent.mkdir(parents=True, exist_ok=True)
    unique = list(dict.fromkeys(target.strip() for target in targets if target.strip()))
    path.write_text("\n".join(unique) + ("\n" if unique else ""))


@dataclass
class WorkflowManager:
    """Manages workflow configurations, deployments, and validations."""

    workspace: Workspace
    version: Version
    _dag_tracer: DAGTracker | None = None

    @property
    def dag_tracer(self):
        if self._dag_tracer is None:
            self._dag_tracer = DAGTracker(self.workspace)
        return self._dag_tracer

    @classmethod
    def deploy(
        cls, workspace: Workspace, version: Version, cached: CachedWorkflowManager
    ):
        try:
            workspace.clean()
            with workspace as data_path:
                cached.deploy(
                    data_path,
                    workspace.address.name,
                    version.url,
                    commit=version.commit,
                )
            self = cls(workspace, version)
            self.check()
            self.export_metadata()
        except (
            OSError,
            subprocess.CalledProcessError,
            UserError,
            ValueError,
            RuntimeError,
        ) as error:
            workspace.clean()
            st.error(f"Failed to deploy workflow: {error}")
            return None
        except BaseException:
            workspace.clean()
            raise
        return self

    @classmethod
    def load(cls, workspace: Workspace):
        """Create a workflow instance from stored metadata."""
        meta_path = workspace.meta_path
        with (meta_path / "details.yml").open("r") as file:
            details = yaml.safe_load(file)
        workflow_manager = cls(
            workspace=workspace,
            version=Version(**details),
        )
        workflow_manager.check()
        return workflow_manager

    @property
    def config_dir(self):
        """Configuration directory path."""
        return self.workspace.data_path / "config"

    @property
    def config_path(self):
        """Path to configuration file if it exists."""
        for ext in ("yml", "yaml"):
            path = self.config_dir / f"config.{ext}"
            if path.exists():
                return path

    @property
    def log_path(self):
        """Snakemake log directory path if it exists."""
        hidden_snankemake_path = self.workspace.data_path / Path(".snakemake")
        if hidden_snankemake_path.is_dir():
            log_path = hidden_snankemake_path / Path("log")
            if log_path.is_dir():
                return log_path

    @property
    def schema_dir(self):
        """Schema directory path."""
        return self.workflow_dir / "schemas"

    @property
    def snakefile_path(self):
        """Path to Snakefile if it exists."""
        for snakefile_dir in (self.workflow_dir, self.workspace.data_path):
            path = snakefile_dir / "Snakefile"
            if path.exists():
                return path

    @property
    def workflow_dir(self):
        """Workflow directory path."""
        return self.workspace.data_path / "workflow"

    def default_target(self):
        """The curated workflow's default Snakemake targets."""
        return _read_targets(self.workspace.meta_path / DEFAULT_TARGET_FILE)

    def new_targets(self):
        """Targets added by generated post-analysis rules."""
        return _read_targets(self.workspace.meta_path / NEW_TARGETS_FILE)

    def targets(self):
        """Curated and generated targets, deduplicated in that order."""
        return list(dict.fromkeys([*self.default_target(), *self.new_targets()]))

    def set_default_target(self, *targets: str):
        """Write the curated default targets into the analysis meta."""
        _write_targets(self.workspace.meta_path / DEFAULT_TARGET_FILE, targets)

    def add_new_target(self, target: str):
        """Append a generated rule output to the new-target list."""
        _write_targets(
            self.workspace.meta_path / NEW_TARGETS_FILE,
            [*self.new_targets(), target],
        )

    def target_command(self):
        """Append curated and generated targets to the Snakemake command."""
        command = self.snakemake_command()
        targets = self.targets()
        if not targets:
            return command
        return f"{command} -- " + " ".join(shlex.quote(target) for target in targets)

    def snakemake_command(self, *, cores: int | None = 2):
        """Build the base Snakemake command for this workflow.

        The post-analysis wrapper, when present, is the entry point; otherwise
        the deployed workflow's Snakefile is used.
        """
        post_analysis = self._post_analysis_path
        snakefile = post_analysis if post_analysis.exists() else self.snakefile_path
        argv = ["snakemake"]
        if cores is not None:
            argv.extend(["-c", str(cores)])
        if snakefile is not None:
            argv.extend(
                ["--snakefile", str(snakefile.relative_to(self.workspace.data_path))]
            )
        return shlex.join(argv)

    def run_snakemake(self, command: str):
        """Run a Snakemake command in the analysis workspace."""
        argv = shlex.split(command)
        if argv and Path(argv[0]).name == "snakemake":
            argv = [sys.executable, "-m", "snakemake", *argv[1:]]
        return subprocess.run(
            argv,
            cwd=str(self.workspace.data_path),
            capture_output=True,
            text=True,
        )

    def list_rules(self) -> list[str]:
        """List rule names using the current workflow entry point."""
        result = self.run_snakemake(
            self.snakemake_command(cores=None) + " --list-rules"
        )
        if result.returncode != 0:
            return []
        return [
            line.split()[0]
            for line in result.stdout.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    def check_output(self, output: str) -> bool:
        """Return whether the workflow can already produce ``output``.

        A new figure output is legal only when Snakemake cannot produce it yet.
        Other workflow failures are reported instead of being treated as a new
        output.
        """
        command = self.snakemake_command(cores=None) + " -n -- " + shlex.quote(output)
        result = self.run_snakemake(command)
        if result.returncode == 0:
            return True
        output = f"{result.stdout or ''}\n{result.stderr or ''}"
        if "No rule to produce" in output or "MissingRuleException" in output:
            return False

        raise RuntimeError(f"Snakemake check failed: {output.strip()[-1000:]}")

    def check(self):
        """Validate key workflow files."""
        if not self.config_path:
            st.error("No config file found!")
            st.stop()

        if not self.snakefile_path:
            st.error("No Snakefile found!")
            st.stop()

    def export_metadata(self):
        """Save workflow metadata to YAML file."""
        details = self.version._asdict()
        self.workspace.meta_path.mkdir(parents=True, exist_ok=True)
        with (self.workspace.meta_path / "details.yml").open("w") as f:
            yaml.safe_dump(details, f)

    def get_config(self) -> dict | None:
        """Load workflow configuration."""
        try:
            if self.config_path:
                return load_yaml(self.config_path.read_text())
        except yaml.YAMLError as e:
            st.error(f"Error parsing config YAML: {e}")
            st.stop()

    def get_log(self, log_file_name: Path):
        """Load log file for specified log file name."""
        log = self.log_path
        if log is None:
            return ""
        with (log / log_file_name).open("r") as file:
            return file.read()

    def get_log_names(self) -> list[str]:
        """Gather names of all available logs."""
        if self.log_path:
            names = [logfile.name for logfile in list(self.log_path.iterdir())]
            return [i for i in names if i.endswith(".snakemake.log")]
        return []

    def get_schema(self, item: str) -> dict | None:
        """Load schema for specified item."""
        for ext in ("yaml", "yml", "json"):
            path = self.schema_dir / f"{item}.schema.{ext}"
            if path.exists():
                return load_yaml(path.read_text())

    def update_configs_from_session_state(self):
        """Update configuration files from Streamlit session state."""
        self.write_config(st.session_state["workflow-config-form"])
        entry: str
        for entry in st.session_state:
            if (
                entry.endswith("-data")
                and entry.startswith("workflow-config-")
                and isinstance(st.session_state[entry], pl.DataFrame)
            ):
                data = st.session_state[entry]
                data_path = self.workspace.data_path / st.session_state[entry[:-5]]
                save_data_table(data, data_path)

    def write_config(self, config: dict):
        """Overwrite configuration file."""
        config_path = self.config_path
        if config_path is None:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            config_path = self.config_dir / "config.yaml"
        with config_path.open("w") as f:
            f.write(dump_yaml(config))

    @property
    def _post_analysis_path(self):
        snakefile = self.snakefile_path
        if snakefile is not None:
            return snakefile.parent / "post_analysis.smk"
        else:
            return self.workflow_dir / "post_analysis.smk"

    @property
    def post_analysis_path(self):
        """Path to the post-analysis Snakefile wrapper, creating it if needed."""
        snakefile = self.snakefile_path
        post_analysis = self._post_analysis_path
        if not post_analysis.exists():
            post_analysis.parent.mkdir(parents=True, exist_ok=True)
            include = f"include: {snakefile.name!r}\n" if snakefile else ""
            post_analysis.write_text(
                "# Post-analysis rules go here.\n"
                "from pathlib import Path\n\n"
                f"{include}"
                "include: 'table_utils.py'\n\n"
                "_read_table_df = read_table\n\n"
                "def read_table(path):\n"
                "    frame = _read_table_df(Path(path), infer=True)\n"
                "    if frame is None:\n"
                "        raise ValueError(f'Failed to read table: {path}')\n"
                "    return frame\n"
            )
        from ...utils import table_utils

        table_utils_file = post_analysis.parent / Path(table_utils.__file__).name
        source = Path(table_utils.__file__).read_text()
        if not table_utils_file.exists() or table_utils_file.read_text() != source:
            table_utils_file.write_text(source)
        return post_analysis


class AnalysisRuntimeManager:
    """Manages workflow execution in tmux sessions."""

    def __init__(self, address: Address):
        self.address = address
        self.analysis_name = str(address)
        self.session_name = f"{address}_session"
        self.tmux_manager = TmuxSessionManager()
        self.output: str | None = None

    def _authorized(self, access: "AccessStore", actor: "Actor") -> bool:
        """Re-check run/stop permission against the current account state."""
        if not access.can_run(actor, self.address):
            st.error("You do not have permission to run or stop this analysis.")
            return False
        return True

    @st.dialog("Analysis Progress", width="large")
    def show(self, access, actor):
        """Show analysis progress dialog & displays real-time output."""
        self.check_status()

        @st.fragment(run_every=2 if self.output else None)
        def progress():
            self.check_status()
            with st.container(height=650):
                st.text(self.output if self.output else "No analysis started.")

        progress()

        c1, c2 = st.columns([0.12, 0.88])
        if c1.button("Close", key=f"{self.analysis_name}-close"):
            st.rerun()
        if c2.button("Stop Analysis", key=f"{self.analysis_name}-stop"):
            if self._authorized(access, actor):
                self.tmux_manager.close_session(self.session_name)

    def check_status(self):
        """Update stored analysis output from tmux session."""
        output = self.tmux_manager.capture_output(self.session_name)
        self.output = output

    def launch(self, command: str):
        """Send an already-prepared command in a new tmux session."""
        session = self.tmux_manager.create_session(self.session_name)
        session.active_window.resize(width=500)  # Extra wide for no artificial \n
        assert session.active_pane is not None
        session.active_pane.send_keys(command)


@dataclass
class Analysis(Entity):
    """Represents an analysis with datasets, workflow, and an analysis manager."""

    datasets: list[Dataset]
    workflow_manager: WorkflowManager
    analysis_run_manager: AnalysisRuntimeManager | None = None

    def show(self, actor, access):
        """Display analysis UI components.

        The analysis is already authorized; ``access`` is required only for the
        actor-level run/stop permission.
        """
        if self.analysis_run_manager is None:
            self.analysis_run_manager = AnalysisRuntimeManager(self.address)
        st.header(self.address, divider=True)
        # TODO: show edit and run time
        st.markdown(self.desc)

        command = self.workflow_manager.target_command()
        self.show_dag(access, actor, command)
        if self.datasets:
            dataset_tabs = st.tabs([str(data.address) for data in self.datasets])
            for dataset_tab, dataset in zip(dataset_tabs, self.datasets, strict=True):
                with dataset_tab:
                    st.dataframe(dataset.sheet)

        if st.button(
            "Check Status",
            key=f"{self.analysis_run_manager.analysis_name}-status_open",
        ):
            self.analysis_run_manager.show(access, actor)

    @property
    def _run_baseline_key(self):
        """Session-state key for the workflow ID before this analysis run.

        Used to detect the newer workflow created by the logger.
        """
        return f"{self.address}-dag-run-baseline"

    @property
    def _tracked_workflow_key(self):
        """``dag_status`` stops polling once this workflow is no longer running."""
        return f"{self.address}-dag-tracked-workflow"

    def show_dag(self, access: AccessStore, actor: Actor, command: str):
        """Show the DAG in a Streamlit component."""
        dag_tracer = self.workflow_manager.dag_tracer
        with st.spinner("Loading DAG..."):
            dag = dag_tracer.refresh(command)
        if dag:
            watching = (
                dag_tracer.running
                or self._run_baseline_key in st.session_state
                or self._tracked_workflow_key in st.session_state
            )

            @st.fragment(run_every=5 if watching else None)
            def dag_status():
                current = dag_tracer.refresh(command)
                if not current:
                    return
                baseline = st.session_state.get(self._run_baseline_key)
                tracked = st.session_state.get(self._tracked_workflow_key)
                if self._run_baseline_key in st.session_state:
                    # Keep polling after launch until the logger identifies a
                    # workflow newer than the one that existed before launch.
                    if (
                        dag_tracer.workflow_id is not None
                        and dag_tracer.workflow_id != baseline
                    ):
                        st.session_state.pop(self._run_baseline_key)
                        st.session_state[self._tracked_workflow_key] = (
                            dag_tracer.workflow_id
                        )
                        tracked = dag_tracer.workflow_id
                elif tracked is None and dag_tracer.running:
                    # The page can also be opened while a workflow is already
                    # running; track that workflow until it finishes.
                    st.session_state[self._tracked_workflow_key] = (
                        dag_tracer.workflow_id
                    )
                    tracked = dag_tracer.workflow_id

                if tracked is not None and (
                    dag_tracer.workflow_id != tracked or not dag_tracer.running
                ):
                    # The tracked workflow has finished (or a newer one has
                    # superseded it), so rerun the app without run_every.
                    st.session_state.pop(self._tracked_workflow_key, None)
                    st.rerun(scope="app")
                if dag_tracer.stale:
                    st.warning(
                        "Run history is much larger than this DAG; "
                        "click 'Refresh state' to rebuild it."
                    )
                files = dag_tracer.files_frame()
                if not files.is_empty():
                    st.subheader("Files")
                    st.dataframe(
                        files[["path", "updated_at", "size"]],
                        width="stretch",
                    )
                process = current.get("progress", {})
                if process:
                    st.subheader(
                        "Analysis running" if dag_tracer.running else "Analysis states"
                    )
                    st.dataframe(pl.DataFrame(process), width="stretch")

            dag_status()

        c1, c2 = st.columns([0.21, 0.79])
        if c1.button("Refresh state", key=f"{self.address.__str__}-dag_refresh"):
            with st.spinner("Exporting DAG..."):
                refreshed = dag_tracer.refresh(command, rebuild=True)
            if refreshed is None:
                st.error("Failed to generate DAG.")
            else:
                st.rerun()
        if self.can_run(actor, access) and c2.button(
            "Run Analysis", key=f"{self.address.__str__}-run_button"
        ):
            if self.run_analysis(access, actor, command):
                st.rerun()

    def run_analysis(self, access, actor, command: str) -> bool:
        """Build/store the DAG before launching the workflow."""
        if not self.analysis_run_manager or not self.analysis_run_manager._authorized(
            access, actor
        ):
            return False
        dag_tracer = self.workflow_manager.dag_tracer
        if dag_tracer.build_and_store(command) is None:
            st.error("Failed to generate DAG; analysis cannot started.")
            return False
        dag_tracer.logger_jobs()
        baseline = dag_tracer.workflow_id
        self.analysis_run_manager.launch(dag_tracer.attach_logger(command))
        st.session_state[self._run_baseline_key] = baseline
        st.session_state.pop(self._tracked_workflow_key, None)
        dag_tracer.refresh(command)
        return True

    @classmethod
    def load(cls, data_store, address):
        """Create Analysis instance from stored data."""
        workspace = data_store.workspace(address)
        desc = workspace.desc
        inputs = (
            workspace.load_sheet("input").iter_rows(named=True)
            if workspace.has_sheet("input")
            else []
        )
        datasets = []
        for i, row in enumerate(inputs):
            dataset_address = Address.from_str(row["datasetid"])
            datasets.append(
                Dataset(
                    address=dataset_address,
                    desc=data_store.workspace(dataset_address).desc,
                    sheet=workspace.load_sheet(f"input/sheet-{i}"),
                    _data_store=data_store,
                ),
            )
        workflow_manager = WorkflowManager.load(workspace)
        analysis_run_manager = AnalysisRuntimeManager(address)
        return cls(address, desc, datasets, workflow_manager, analysis_run_manager)

    def write_entity(self, workspace: Workspace):
        """Persist the description and input sheets (not the run config)."""
        workspace.store_desc(self.desc)
        sheets = {
            str(dataset.address): dataset.sheet
            for dataset in self.datasets
            if dataset.sheet is not None
        }
        index = pl.DataFrame({"datasetid": list(sheets)})
        workspace.store_sheet(index, "input")
        for position, row in enumerate(index.iter_rows(named=True)):
            workspace.store_sheet(sheets[row["datasetid"]], f"input/sheet-{position}")

    def store(self, data_store: DataStore, files: dict[str, bytes] | None = None):
        """Save analysis state to storage.

        ``files`` are pre-generated workspace files -- a curated workflow's
        converted config and declared tables; when given, the legacy
        scan-and-guess path is skipped.
        """
        workspace = data_store.workspace(self.address)
        self.write_entity(workspace)

        if files is not None:
            workspace.store_init_files(files)
        else:  # TODO: remove this legacy path once the new workflow is fully adopted
            dataset_entities = {
                str(dataset.address): dataset.list_files(FileType.DATA)[
                    "name"
                ].to_list()
                for dataset in self.datasets
                if dataset.sheet is not None
            }

            self.workflow_manager.update_configs_from_session_state()
            # FIXME: only update tables for 'workflow-config-*-data'
            for path_obj in self.workflow_manager.workspace.data_path.rglob("*"):
                if path_obj.is_file() and path_obj.suffix in (".tsv", ".csv", ".xlsx"):
                    self.update_data_paths(path_obj, dataset_entities)

        for key in list(st.session_state):
            if isinstance(key, str) and key.startswith("workflow-"):
                del st.session_state[key]
        st.session_state["workflow-refresh"] = True  # Removing cache of the workflow

    def update_data_paths(self, path_obj: Path, dataset_entities: dict[str, list]):
        """Update dataset paths in data tables."""
        data = load_data_table(path_obj)
        if data is None:
            return
        updated_groups = []
        relative_to_analysis = "../" * (len(self.address.categories) + 3)
        for datasetid, group in data.group_by("datasetid"):
            if not datasetid:
                updated_groups.append(group)
                continue
            dataset_entries = dataset_entities.get(datasetid[0], [])
            updated_group = group.with_columns(
                [
                    pl.when(pl.col(col).is_in(dataset_entries).all())
                    .then(
                        pl.format(relative_to_analysis + f"{pl.col('datasetid')}/{col}")
                    )
                    .otherwise(col)
                    .alias(col)
                    for col in group.columns
                ],
            )
            updated_groups.append(updated_group)

        updated_data = (
            pl.concat(updated_groups) if len(updated_groups) > 1 else updated_groups[0]
        )
        save_data_table(updated_data, path_obj)

    def workflow_files(self):
        """original files and generated files in the workflow directory.

        All recorded previously
        """
        for path in self.workflow_manager.workspace.list_init_files():
            file = self.workflow_manager.workspace.data_path / path
            if file.exists():
                yield path
        frame = self.workflow_manager.dag_tracer.files_frame()
        if not frame.is_empty():
            for path in frame.filter(pl.col("size").is_not_null())["path"].to_list():
                yield path
