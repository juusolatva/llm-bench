#[cfg(test)]
mod harness_tests {
    use solution::parse_csv_line;
    /// Calls parse_csv_line; a panic in the solution becomes an Err naming the call.
    fn harness_call(line: &str) -> Result<Result<Vec<String>, String>, String> {
        std::panic::catch_unwind(|| parse_csv_line(line)).map_err(|e| {
            let msg = e.downcast_ref::<&str>().map(|m| m.to_string()).or_else(|| e.downcast_ref::<String>().cloned());
            format!("parse_csv_line({:?}) panicked: {}", line, msg.unwrap_or_default())
        })
    }
    fn harness_ok(line: &str, want: &[&str], fails: &mut Vec<String>) {
        let want: Vec<String> = want.iter().map(|s| s.to_string()).collect();
        match harness_call(line) {
            Err(panic) => fails.push(panic),
            Ok(got) => if got.as_ref() != Ok(&want) {
                fails.push(format!("parse_csv_line({:?}): got {:?}, want Ok({:?})", line, got, want));
            },
        }
    }
    fn harness_err(line: &str, fails: &mut Vec<String>) {
        match harness_call(line) {
            Err(panic) => fails.push(panic),
            Ok(got) => if got.is_err() {} else {
                fails.push(format!("parse_csv_line({:?}): got {:?}, want an Err", line, got));
            },
        }
    }
    /// Fails the test with every failed check, not only the first.
    fn harness_finish(fails: Vec<String>) {
        assert!(fails.is_empty(), "{} check(s) failed:\n{}", fails.len(), fails.join("\n"));
    }

    #[test] fn plain() {
        let mut f = Vec::new();
        harness_ok("a,b,c", &["a", "b", "c"], &mut f);
        harness_ok("", &[""], &mut f);
        harness_ok("a,,c", &["a", "", "c"], &mut f);
        harness_ok(",", &["", ""], &mut f);
        harness_ok(" a , b ", &[" a ", " b "], &mut f);
        harness_finish(f);
    }
    #[test] fn quoted() {
        let mut f = Vec::new();
        harness_ok("\"x,y\",z", &["x,y", "z"], &mut f);
        harness_ok("a,\"b\",c", &["a", "b", "c"], &mut f);
        harness_ok("\"a\",", &["a", ""], &mut f);
        harness_ok("\"he said \"\"hi\"\"\"", &["he said \"hi\""], &mut f);
        harness_ok("\"\"", &[""], &mut f);
        harness_ok("a,\"\"", &["a", ""], &mut f);
        harness_ok("é,\"ü,ß\"", &["é", "ü,ß"], &mut f);
        harness_finish(f);
    }
    #[test] fn errors() {
        let mut f = Vec::new();
        harness_err("\"abc", &mut f);
        harness_err("\"a\"b", &mut f);
        harness_err("a\"b", &mut f);
        harness_err("x,\"a\"\"", &mut f);
        harness_err("\"a\"b\"c\"", &mut f);
        harness_err("\"a\" \"b\"", &mut f);
        harness_err("a\"b\"", &mut f);
        harness_err(" \"a\"", &mut f);
        harness_err("\"a\" ,b", &mut f);
        harness_finish(f);
    }
}
