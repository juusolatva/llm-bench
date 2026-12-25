set -u
export LC_ALL=C
SOL="$PWD/solution.sh"
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
T=$(mktemp -d) || exit 1
trap 'rm -rf "$T"' EXIT
cd "$T" || exit 1

# mk DATE PATH: create PATH containing its own name, modified at DATE (see changed).
mk() { printf '%s\n' "${2##*/}" > "$2" && touch -d "$1" "$2"; }
# changed DIR: the files under DIR that no longer contain their own name, quoted and space-separated.
changed() {
    find "$1" -type f | sort | while IFS= read -r f; do
        [ "$(cat -- "$f")" = "${f##*/}" ] || printf " '%s'" "$f"
    done
}
# untouched CASE DIR: fail if a file left in DIR was modified.
untouched() {
    local c
    c=$(changed "$2")
    [ -z "$c" ] || fail "$1: modified these files, want the files that are kept left untouched (each contained its own name):$c"
}

# said: what the solution printed, for messages about wrong files (its errors usually show why).
said() { printf 'its stdout: %q, stderr: %q' "$(head -c 1000 out)" "$(head -c 1000 err)"; }

# The modification times are deliberately not in name order.
setup() {
    rm -rf d; mkdir -p d/sub
    mk '2024-01-03' 'd/db 1.bak'
    mk '2024-01-01' 'd/db 2.bak'
    mk '2024-01-04' 'd/db 3.bak'
    mk '2024-01-02' 'd/db 4.bak'
    mk '2023-01-01' 'd/notes.txt'
    mk '2023-01-01' 'd/notes.bak.txt'
    mk '2023-01-01' 'd/xbak'
    mk '2020-01-01' 'd/sub/old.bak'
    mkdir 'd/new dir.bak'
    mk '2024-01-05' 'd/new dir.bak/inner.bak'
    touch -d '2024-01-05' 'd/new dir.bak'
}
files="DIR d containing 'db 1.bak' (modified 2024-01-03), 'db 2.bak' (2024-01-01), 'db 3.bak' (2024-01-04), \
'db 4.bak' (2024-01-02), 'notes.txt', 'notes.bak.txt', 'xbak' (each 2023-01-01), 'sub/old.bak' (2020-01-01) and \
a directory 'new dir.bak' (2024-01-05) holding 'inner.bak' (2024-01-05), each file containing its own name"
listing() { (cd d && find . -type f | sort); }
# snapshot: every file under d with its modification time, to tell a touched file from an untouched one.
snapshot() { (cd d && find . -type f -printf '%p\t%T@\n' | sort); }

setup
snapshot > before
bash "$SOL" d 2 > out 2> err < /dev/null || fail "bash solution.sh d 2 with $files: exit status $?, want 0 (stderr: $(cat err))"
printf '%s\n' './db 1.bak' './db 3.bak' './new dir.bak/inner.bak' './notes.bak.txt' './notes.txt' './sub/old.bak' './xbak' > want
listing > got
cmp -s got want || { diff want got >&2; fail "bash solution.sh d 2 with $files: wrong files left in d (diff above: < want, > got; $(said))"; }
untouched "bash solution.sh d 2 with $files" d
snapshot > after
[ -z "$(comm -13 before after)" ] || fail "bash solution.sh d 2 with $files: changed the modification time of kept files: $(comm -13 before after | cut -f1 | paste -sd ' ' -); want them left untouched"
sort out > got
printf '%s\n' 'd/db 2.bak' 'd/db 4.bak' > want
cmp -s got want || { diff want got >&2; fail "bash solution.sh d 2 with $files: wrong deleted paths printed, sorted here (diff above: < want, > got)"; }

setup
bash "$SOL" d 0 > out 2> err < /dev/null || fail "bash solution.sh d 0 with $files: exit status $?, want 0 (stderr: $(cat err))"
printf '%s\n' './new dir.bak/inner.bak' './notes.bak.txt' './notes.txt' './sub/old.bak' './xbak' > want
listing > got
cmp -s got want || { diff want got >&2; fail "bash solution.sh d 0 with $files: wrong files left in d, want every .bak directly in d deleted (diff above: < want, > got; $(said))"; }
untouched "bash solution.sh d 0 with $files" d
sort out > got
printf '%s\n' 'd/db 1.bak' 'd/db 2.bak' 'd/db 3.bak' 'd/db 4.bak' > want
cmp -s got want || { diff want got >&2; fail "bash solution.sh d 0 with $files: wrong deleted paths printed, sorted here (diff above: < want, > got)"; }

# DIR with a space and a leading "./", printed exactly as given. The hidden file is only in this case: in d it would
# change the order in which a glob lists the files, which can hide a sorting bug.
mydir="DIR 'my dir' containing 'new.bak' (modified 2024-01-01), 'old.bak' (2023-01-01) and '.hidden old.bak' (2022-01-01)"
rm -rf 'my dir'; mkdir 'my dir'
touch -d '2024-01-01' 'my dir/new.bak'
touch -d '2023-01-01' 'my dir/old.bak'
touch -d '2022-01-01' 'my dir/.hidden old.bak'
bash "$SOL" './my dir' 1 > out 2> err < /dev/null || fail "bash solution.sh './my dir' 1 with $mydir: exit status $?, want 0 (stderr: $(cat err))"
sort out > got
printf '%s\n' './my dir/.hidden old.bak' './my dir/old.bak' > want
cmp -s got want || { diff want got >&2; fail "bash solution.sh './my dir' 1 with $mydir: wrong output, sorted here, want the deleted paths as DIR/NAME with DIR exactly as given (diff above: < want, > got; stderr: $(head -c 1000 err))"; }
[ -e 'my dir/new.bak' ] && [ ! -e 'my dir/old.bak' ] && [ ! -e 'my dir/.hidden old.bak' ] || fail "bash solution.sh './my dir' 1 with $mydir: want only 'my dir/new.bak' kept ($(said))"

setup
bash "$SOL" d 10 > out 2> err < /dev/null || fail "bash solution.sh d 10 with $files: exit status $?, want 0 (stderr: $(cat err))"
listing > got
setup
listing > want
cmp -s got want || { diff want got >&2; fail "bash solution.sh d 10 with $files: wrong files left in d, want nothing deleted (diff above: < want, > got; $(said))"; }
untouched "bash solution.sh d 10 with $files" d
[ ! -s out ] || fail "bash solution.sh d 10 with $files: printed $(cat out), want no output (nothing deleted)"

# A valid DIR without any .bak file directly in it is not a usage error: exit status 0, no output, nothing deleted.
nobak="DIR 'no bak' containing 'x.bak.txt', 'xbak', 'with space.txt' and a directory 'y.bak' (which holds 'z.bak'), \
each file containing its own name"
rm -rf 'no bak'; mkdir -p 'no bak/y.bak'
for f in 'no bak/x.bak.txt' 'no bak/xbak' 'no bak/with space.txt' 'no bak/y.bak/z.bak'; do mk '2023-01-01' "$f"; done
(cd 'no bak' && find . | sort) > want
bash "$SOL" 'no bak' 2 > out 2> err < /dev/null || fail "bash solution.sh 'no bak' 2 with $nobak: exit status $?, want 0 (stderr: $(head -c 2000 err))"
[ ! -s out ] || fail "bash solution.sh 'no bak' 2 with $nobak: printed $(head -c 2000 out), want no output (nothing deleted)"
(cd 'no bak' && find . | sort) > got
cmp -s got want || { diff want got >&2; fail "bash solution.sh 'no bak' 2 with $nobak: entries of 'no bak' changed, want nothing deleted (diff above: < want, > got; $(said))"; }
untouched "bash solution.sh 'no bak' 2 with $nobak" 'no bak'

setup
listing > pristine
# usage_error ARG...: the solution must reject these arguments with exit status 1 and a message on stderr.
usage_error() {
    local shown='with no arguments ' rc
    [ "$#" -eq 0 ] || shown=$(printf "'%s' " "$@")
    bash "$SOL" "$@" > out 2> err < /dev/null
    rc=$?
    [ "$rc" -eq 1 ] || fail "bash solution.sh ${shown}(wrong usage; d is a directory, d/notes.txt a file, nodir does not exist): exit status $rc, want 1"
    [ -s err ] || fail "bash solution.sh ${shown}(wrong usage): no error message on stderr"
    listing > got
    cmp -s got pristine || { diff pristine got >&2; fail "bash solution.sh ${shown}(wrong usage) deleted files in d (diff above: < want, > got)"; }
}
usage_error
usage_error d
usage_error d 1 x
usage_error d -1
usage_error d abc
usage_error d 1x
usage_error d ''
usage_error nodir 1
usage_error d/notes.txt 1
echo 'harness: all checks passed'
