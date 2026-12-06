# Sourced by replays: runs one command as an agent's tool call would, writes it to the tester's trace, and prints its output.
step() {
    local output status=0
    output=$("$@" 2>&1) || status=$?
    python3 -c 'import json, sys; print(json.dumps({"command": sys.argv[1], "exit_code": int(sys.argv[2]), "output": sys.argv[3]}))' \
        "$*" "$status" "$output" >> "$HARNESS_TEST_TRACE"
    printf '%s\n' "$output"
    return "$status"
}
