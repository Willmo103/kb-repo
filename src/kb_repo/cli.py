import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from .config import Config
from .database import init_repo_db
from .process import scan_and_index_repos

console = Console()
config = Config()
PID_FILE = config.root / "repo_watcher.pid"

kb_repo_cli = typer.Typer(
    help="CLI for `kb-repo` - scan and track Git repositories in the kb stack."
)

watch_app = typer.Typer(help="Manage the repository file watcher background daemon.")
kb_repo_cli.add_typer(watch_app, name="watch")


def is_pid_running(pid: int) -> bool:
    """Check if process with PID is currently active."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if handle == 0:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


@kb_repo_cli.command("add")
def add_path(path: str = typer.Argument(..., help="Path of directory to add to repo scan config")):
    """Add a directory to the repository scan paths list."""
    resolved_path = Path(path).resolve()
    if not resolved_path.is_dir():
        console.print(f"[bold red]Error: Path is not a valid directory: {path}[/bold red]")
        raise typer.Exit(code=1)

    repo_config = config.load_repo_config()
    scan_paths = repo_config.get("scan_paths", [])

    path_str = resolved_path.as_posix()
    if path_str in scan_paths:
        console.print(f"[yellow]Path is already configured to be scanned: {path_str}[/yellow]")
        return

    scan_paths.append(path_str)
    repo_config["scan_paths"] = scan_paths
    config.save_repo_config(repo_config)
    console.print(f"[green]Successfully added path to scan list: {path_str}[/green]")


@kb_repo_cli.command("remove")
def remove_path(path: str = typer.Argument(..., help="Path of directory to remove from scan config")):
    """Remove a directory from the repository scan paths list."""
    resolved_path = Path(path).resolve()
    path_str = resolved_path.as_posix()

    repo_config = config.load_repo_config()
    scan_paths = repo_config.get("scan_paths", [])

    if path_str not in scan_paths:
        # Fallback to direct string match if resolve differs
        path_str = path

    if path_str not in scan_paths:
        console.print(f"[bold red]Error: Path not found in scan config: {path_str}[/bold red]")
        raise typer.Exit(code=1)

    scan_paths.remove(path_str)
    repo_config["scan_paths"] = scan_paths
    config.save_repo_config(repo_config)
    console.print(f"[green]Successfully removed path from scan list: {path_str}[/green]")


@kb_repo_cli.command("list-paths")
def list_paths():
    """List all directories configured to be scanned for repositories."""
    repo_config = config.load_repo_config()
    scan_paths = repo_config.get("scan_paths", [])

    if not scan_paths:
        console.print("[yellow]No scan paths configured. Use 'kb-repo add <path>' to add one.[/yellow]")
        return

    console.print("[bold cyan]Configured Repository Scan Paths:[/bold cyan]")
    for p in scan_paths:
        console.print(f" - {p}")


@kb_repo_cli.command("scan")
def scan(
    dry_run: bool = typer.Option(False, "--dry-run", "-d", help="Run scan without database writes.")
):
    """Scan configured paths for Git repositories and index file metadata/contents."""
    db = config.get_db()
    if not dry_run:
        init_repo_db(db)

    repo_config = config.load_repo_config()
    scan_paths = repo_config.get("scan_paths", [])

    if not scan_paths:
        console.print("[bold red]No scan paths configured. Please run 'kb-repo add <path>' first.[/bold red]")
        raise typer.Exit(code=1)

    console.print("[bold blue]Starting scan of paths for repositories...[/bold blue]")
    count = scan_and_index_repos(scan_paths, db, dry_run=dry_run)
    console.print(f"[bold green]Scan finished. Found and indexed {count} repositories.[/bold green]")


@kb_repo_cli.command("list")
def list_repos():
    """List all tracked repositories and their indexed file counts."""
    db = config.get_db()
    init_repo_db(db)

    repos = db.execute_returning_dicts("SELECT * FROM repos ORDER BY files DESC")
    if not repos:
        console.print("[yellow]No repositories tracked in database. Run 'kb-repo scan' to find repositories.[/yellow]")
        return

    table = Table(title="Tracked Repositories")
    table.add_column("Name", style="cyan")
    table.add_column("Path", style="magenta")
    table.add_column("Files Indexed", justify="right", style="green")

    for r in repos:
        table.add_row(r["name"], r["path"], str(r["files"]))

    console.print(table)


@watch_app.command("run")
def watch_run():
    """Run the file watcher synchronously in the foreground."""
    from .watcher import run_watcher
    console.print("[bold blue]Starting file watcher in foreground (Press Ctrl+C to exit)...[/bold blue]")
    try:
        run_watcher()
    except KeyboardInterrupt:
        console.print("\n[yellow]Watcher stopped.[/yellow]")


@watch_app.command("start")
def watch_start():
    """Start the repository file watcher in the background as a detached daemon."""
    config.root.mkdir(parents=True, exist_ok=True)

    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
            if is_pid_running(pid):
                console.print(f"[yellow]Watcher is already running (PID: {pid}).[/yellow]")
                raise typer.Exit()
        except ValueError:
            pass

    executable = sys.executable
    if sys.platform == "win32" and executable.endswith("python.exe"):
        w_executable = executable[:-10] + "pythonw.exe"
        if Path(w_executable).exists():
            executable = w_executable

    project_dir = Path(__file__).resolve().parent.parent.parent
    creationflags = 0
    if sys.platform == "win32":
        creationflags = 0x00000008 | 0x08000000

    try:
        proc = subprocess.Popen(
            [
                executable,
                "-c",
                "import kb_repo.watcher; kb_repo.watcher.run_watcher()",
            ],
            cwd=str(project_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        PID_FILE.write_text(str(proc.pid))
        console.print(f"[green]Started background watcher process (PID: {proc.pid}).[/green]")
    except Exception as e:
        console.print(f"[bold red]Failed to start background watcher: {e}[/bold red]")


@watch_app.command("stop")
def watch_stop():
    """Stop the background repository file watcher process."""
    if not PID_FILE.exists():
        console.print("[yellow]No active watcher process found (no PID file).[/yellow]")
        return

    try:
        pid = int(PID_FILE.read_text().strip())
        if is_pid_running(pid):
            console.print(f"Terminating watcher process {pid}...")
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass

            for _ in range(10):
                if not is_pid_running(pid):
                    break
                time.sleep(0.1)

            if is_pid_running(pid):
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    os.kill(pid, signal.SIGKILL)

            console.print("[green]Watcher stopped.[/green]")
        else:
            console.print(f"Watcher process {pid} is not running. Cleaning up stale PID file.")
    except ValueError:
        console.print("Stale PID file detected. Cleaning up.")
    except Exception as e:
        console.print(f"[bold red]Error while stopping watcher: {e}[/bold red]")
    finally:
        PID_FILE.unlink(missing_ok=True)


@watch_app.command("status")
def watch_status():
    """Query the status of the background watcher."""
    if not PID_FILE.exists():
        console.print("[yellow]Watcher is stopped.[/yellow]")
        return

    try:
        pid = int(PID_FILE.read_text().strip())
        if is_pid_running(pid):
            console.print(f"[green]Watcher is running (PID: {pid}).[/green]")
        else:
            console.print(f"[yellow]Watcher is stopped (stale PID file: {pid}).[/yellow]")
    except ValueError:
        console.print("[red]Watcher status unknown (invalid PID file).[/red]")


if __name__ == "__main__":
    kb_repo_cli()
