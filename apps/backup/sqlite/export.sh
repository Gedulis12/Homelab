#!/bin/sh
set -eu
umask 077

fail() {
    echo "$1" >&2
    exit 1
}

work=$(mktemp -d /tmp/k8up-sqlite.XXXXXX)
trap 'rm -rf "$work"' EXIT
trap 'exit 1' HUP INT TERM
cd "$work"

# Keep the SQLite shell command independent of any user-supplied filenames.
export_db() {
    [ -f "$1" ] && [ -s "$1" ] || fail "Missing or empty database: $1"
    sqlite3 -readonly -bail "$1" '.timeout 30000' '.backup snapshot.sqlite' >/dev/null
    # Only the scratch copy changes journal mode. Archive it as a standalone file.
    sqlite3 -bail snapshot.sqlite 'PRAGMA journal_mode=DELETE;' >/dev/null
    has_tables=$(sqlite3 -readonly -bail snapshot.sqlite \
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*');")
    [ "$has_tables" = 1 ] || fail "No application tables: $1"
    check=$(sqlite3 -readonly -bail snapshot.sqlite 'PRAGMA integrity_check;')
    [ "$check" = ok ] || fail "SQLite integrity_check failed: $1"
    sqlite3 -readonly -bail snapshot.sqlite '.dump' > "$2.sql"
    [ "$(tail -n 1 "$2.sql")" = 'COMMIT;' ] || fail "Incomplete SQLite dump: $1"
    mv snapshot.sqlite "$2.sqlite"
}

if [ "$1" = actualbudget ]; then
    users=$2/user-files
    [ -d "$users" ] && [ -r "$users" ] && [ -x "$users" ] || fail 'Cannot list Actual Budget files'
    mkdir archive
    export_db "$2/server-files/account.sqlite" archive/account
    for db in "$users"/*.sqlite; do
        [ "$db" != "$users/*.sqlite" ] || [ -e "$db" ] || continue
        name=${db##*/}
        [ "$name" != account.sqlite ] || fail 'Duplicate account.sqlite in Actual Budget archive'
        export_db "$db" "archive/${name%.sqlite}"
    done
    for blob in "$users"/*.blob; do
        [ "$blob" != "$users/*.blob" ] || [ -e "$blob" ] || continue
        cp "$blob" archive/
    done
    if [ -e "$2/.migrate" ]; then
        cp "$2/.migrate" archive/
    fi
    tar -czf payload.tar.gz -C archive .
    cat payload.tar.gz
else
    export_db "$1" backup
    cat backup.sql
fi
