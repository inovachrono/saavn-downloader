import getpass
import json
import os
import sys

from scripts import helper
from scripts.content.album import Album
from scripts.content.artist import Artist
from scripts.content.playlist import Playlist
from scripts.content.song import Song
from scripts.download_manager import LimitReached, Manager
from scripts.helper import RECOVERABLE_ERRORS, SaavnError, create_session, parse_args, scan_url
from scripts.library import Api, Database, Library, import_albums, read_listing
from scripts.saavnaccount import Account

CONTENT_TYPES = {"album": Album, "playlist": Playlist, "song": Song}
HERE = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(HERE, "Downloads")
DB_PATH = os.path.join(HERE, "saavn.db")


def read_urls(filepath):
    with open(filepath, encoding="utf-8-sig") as f:
        return [line.strip() for line in f if line.strip()]


def run_account(args, session, manager):
    if args.clone and args.create == args.copy:
        print("Use -clone with exactly one of -create or -copy")
        return False
    if not (args.playlists or args.albums or args.shows or args.clone or args.create):
        print("With -user, choose one of -p, -a, -s, -clone or -create")
        return False
    if args.dry_run and (args.clone or args.create):
        print("--dry-run can't be used with -clone or -create")
        return False

    email = args.email or input("Enter your email for JioSaavn: ").strip()
    password = args.password or getpass.getpass("Enter your password for JioSaavn: ")
    account = Account(session, manager, email, password)

    if args.playlists:
        account.download_playlists()
    elif args.albums:
        account.download_albums()
    elif args.shows:
        account.download_shows()
    elif args.clone:
        return account.clone_interactive(create_new=args.create)
    else:
        return account.create_user()
    return True


def run_downloads(args, session, manager):
    urls = []
    if args.url:
        urls.append(args.url)
    if args.file:
        urls.extend(read_urls(args.file))
    if not urls:
        urls = [input("Enter the URL: ").strip()]

    failed = 0
    for url in urls:
        kind = scan_url(url)
        try:
            if kind == "artist":
                Artist(session, manager, songs_only=args.song).start_download(url)
            elif kind in CONTENT_TYPES:
                CONTENT_TYPES[kind](session, manager).start_download(url)
            else:
                print(f"Invalid URL: {url}")
                failed += 1
        except RECOVERABLE_ERRORS as e:
            print(f"Failed to download {url}: {e}")
            failed += 1
    return failed == 0


def library_command(args):
    commands = [name for name in ("scan", "scan_listing", "forget", "import_albums") if getattr(args, name) is not None]
    return commands[0] if len(commands) == 1 else commands or None


def check_args(args):
    if args.limit is not None and args.limit < 1:
        return "--limit must be 1 or more"
    command = library_command(args)
    if isinstance(command, list):
        return "Use one of --scan, --scan-listing, --forget and --import-albums at a time"
    if args.no_db and (args.no_api or args.refresh or args.db or args.library or command):
        return "--no-api, --refresh, --db, --library and the library commands need the database, so they can't be used with --no-db"
    if command == "scan_listing" and not args.library:
        return "--scan-listing needs --library, a name for the library the listing came from"
    if args.no_api and args.refresh:
        return "Use only one of --no-api and --refresh"
    if args.no_api and args.user:
        return "-user signs in through the API, so it can't be used with --no-api"
    return None


def run_library_command(args, db, command):
    out_folder = args.outFolder or DOWNLOAD_DIR
    if command == "scan":
        library = Library(db, args.library, root=args.scan or out_folder)
        if not os.path.isdir(library.root):
            print(f"No folder at {library.root}")
            return 1
        recorded, skipped, missing = library.scan_folder()
    elif command == "scan_listing":
        library = Library(db, args.library)
        with open(args.scan_listing, encoding="utf-8-sig") as f:
            recorded, skipped, missing = library.scan(read_listing(f.read()))
    elif command == "forget":
        library = Library(db, args.library, root=out_folder)
        marked = sum(library.forget(target) for target in args.forget)
        print(f"Marked {marked} file(s) as removed on purpose")
        return 0 if marked else 1
    else:
        with open(args.import_albums, encoding="utf-8-sig") as f:
            imported, rejected = import_albums(db, json.load(f))
        print(f"Imported {imported} album(s)")
        if rejected:
            print(f"Left out {len(rejected)} without the details tags need: {', '.join(rejected)}")
        return 0
    print(f"{library.name}: recorded {recorded} song(s), left out {skipped} other file(s), {missing} no longer there")
    return 0


def main(argv=None):
    args = parse_args(argv)
    problem = check_args(args)
    if problem:
        print(problem)
        return 2
    session = create_session()
    db = None
    if not args.no_db:
        try:
            db = Database(args.db or DB_PATH)
        except (SaavnError, OSError) as e:
            print(f"Error: {e}")
            return 2
        command = library_command(args)
        if command:
            try:
                return run_library_command(args, db, command)
            except (SaavnError, OSError, ValueError) as e:
                print(f"Error: {e}")
                return 1
            finally:
                db.close()
        helper.API_THROTTLE.store = db
    out_folder = args.outFolder or DOWNLOAD_DIR
    api = Api(session, db, offline=args.no_api, refresh=args.refresh)
    library = Library(db, args.library, root=out_folder) if db else None
    manager = Manager(session, out_folder, dry_run=args.dry_run, limit=args.limit, api=api, library=library)
    try:
        ok = run_account(args, session, manager) if args.user else run_downloads(args, session, manager)
    except RECOVERABLE_ERRORS as e:
        print(f"Error: {e}")
        ok = False
    except LimitReached:
        print(f"Stopped at --limit {args.limit}")
        ok = True
    except KeyboardInterrupt:
        print("\nCancelled")
        return 130
    finally:
        if db is not None:
            helper.API_THROTTLE.store = None
            db.close()
    ok = ok and manager.failures == 0
    print("DONE" if ok else "Finished with errors")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
