//! Regular expressions as MongoDB runs them: PCRE2 in UTF mode, without Unicode properties for
//! `\d`, `\w`, `\s` and `\b` (they are ASCII), and the options `i`, `m`, `s`, `u` and `x`.
//!
//! The pattern is translated to the syntax of [`fancy_regex`], spelling out what differs: the
//! ASCII classes, `$` (which matches before a final newline), multiline `^` (which does not match
//! after a final newline), and the options, which the translation applies itself (`i` leaves
//! Unicode properties alone, as in PCRE2). Constructs that PCRE2 has and the translation does not
//! (recursion and subroutine calls, conditionals, verbs, `\K`, references to groups that come
//! later) are refused with [`Error::NotImplemented`], so that no pattern is answered with a
//! guess; so is a match that takes more backtracking steps than [`BACKTRACK_LIMIT`].

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, LazyLock};

use super::deadline;
use super::error::{Error, Result};

/// The longest pattern, in bytes, that MongoDB 7.0 and 8.0 accept (measured: docs/parity).
const MAX_PATTERN_LENGTH: usize = 32_764;
/// The largest count of a `{n,m}` quantifier.
const MAX_REPEAT: u32 = 65_535;
/// How deep groups nest at most (PCRE2's default `parens_nest_limit`).
const MAX_GROUP_DEPTH: usize = 250;
/// The largest group number a reference may name.
const MAX_GROUP_NUMBER: usize = 65_535;
/// The longest group name, in bytes.
const MAX_NAME_LENGTH: usize = 32;
/// How many backtracking steps a match may take (the magnitude of PCRE2's default match limit).
/// Assertions (`\b`, `$`, lookarounds) run in `fancy_regex`'s backtracking engine, whose steps add
/// up over the start positions of a long text; a match that needs more is refused rather than
/// answered.
pub const BACKTRACK_LIMIT: usize = 10_000_000;

/// The ASCII word characters (`\w` without Unicode properties).
const WORD: &str = "0-9A-Za-z_";
/// The ASCII white space of `\s`: space, tab, newline, vertical tab, form feed, carriage return.
const SPACE: &str = r"\t\n\x0B\x0C\r ";
/// The horizontal white space of `\h` (Unicode, as PCRE2 defines it without properties).
const HSPACE: &str = r"\t \xA0\x{1680}\x{180E}\x{2000}-\x{200A}\x{202F}\x{205F}\x{3000}";
/// The vertical white space of `\v`.
const VSPACE: &str = r"\n\x0B\x0C\r\x{85}\x{2028}\x{2029}";

/// The sizes each automaton of a pattern may take compiled, tried in turn: a pattern is charged
/// the first it compiles within, for each automaton it may compile to ([`pieces`]). The last is
/// the most one automaton may take.
const COMPILED_SIZES: [usize; 4] = [16 << 10, 256 << 10, 4 << 20, 64 << 20];
/// The most the compiled patterns that exist at once may take together, as [`COMPILED_SIZES`]
/// charges them: a command whose patterns would take more (an `$in` or `$or` of many large
/// ones, which a server compiles in far less) is refused rather than let it exhaust the memory
/// of the process.
pub const COMPILED_LIMIT: usize = 512 << 20;

/// What the compiled patterns that exist take, as [`COMPILED_SIZES`] charges them.
static COMPILED: AtomicUsize = AtomicUsize::new(0);

/// The share of [`COMPILED_LIMIT`] a compiled pattern holds, given back when the last copy of
/// the pattern is dropped.
#[derive(Debug)]
struct Reserved(usize);

impl Reserved {
    /// Reserves `size`, or refuses when the patterns that exist would take more than
    /// [`COMPILED_LIMIT`] with it.
    fn take(size: usize) -> Option<Self> {
        COMPILED
            .try_update(Ordering::AcqRel, Ordering::Acquire, |taken| {
                taken.checked_add(size).filter(|total| *total <= COMPILED_LIMIT)
            })
            .ok()
            .map(|_| Reserved(size))
    }
}

impl Drop for Reserved {
    fn drop(&mut self) {
        COMPILED.fetch_sub(self.0, Ordering::AcqRel);
    }
}

/// A compiled `$regex`.
#[derive(Clone, Debug)]
pub struct Regex {
    pattern: String,
    options: String,
    compiled: fancy_regex::Regex,
    _reserved: Arc<Reserved>,
}

impl Regex {
    /// Compiles a pattern with MongoDB's options, refusing what MongoDB refuses.
    pub fn new(pattern: &str, options: &str) -> Result<Self> {
        let mut flags = Flags::default();
        for flag in options.chars() {
            match flag {
                'i' => flags.caseless = true,
                'm' => flags.multiline = true,
                's' => flags.dotall = true,
                'x' => flags.extended = true,
                'u' => {}
                other => {
                    return Err(Error::server(51108, format!(" invalid flag in regex options: {other}")));
                }
            }
        }
        if pattern.contains('\0') {
            return Err(Error::bad_value("Regular expression cannot contain an embedded null byte"));
        }
        if pattern.len() > MAX_PATTERN_LENGTH {
            return Err(invalid("pattern string is longer than the limit set by the application"));
        }
        let translated = Translator::new(pattern, flags).translate()?;
        let pieces = pieces(&translated);
        let mut failure = None;
        for size in COMPILED_SIZES {
            let Some(reserved) = Reserved::take(size.saturating_mul(pieces)) else {
                return Err(Error::not_implemented(format!(
                    "the regular expression /{pattern}/ past the {} MiB that the compiled patterns of \
                     the commands that run may take",
                    COMPILED_LIMIT >> 20
                )));
            };
            match fancy_regex::RegexBuilder::new(&translated)
                .backtrack_limit(BACKTRACK_LIMIT)
                .delegate_size_limit(size)
                .build()
            {
                Ok(compiled) => {
                    let (pattern, options) = (pattern.to_owned(), options.to_owned());
                    return Ok(Regex { pattern, options, compiled, _reserved: Arc::new(reserved) });
                }
                // Too large for this size, or refused whatever the size: the next size tells.
                Err(error) => failure = Some(error),
            }
        }
        let error = failure.map(|error| error.to_string()).unwrap_or_default();
        Err(Error::not_implemented(format!("the regular expression /{pattern}/ ({error})")))
    }

    /// The pattern as given.
    pub fn pattern(&self) -> &str {
        &self.pattern
    }

    /// The options as given.
    pub fn options(&self) -> &str {
        &self.options
    }

    /// Whether the pattern matches somewhere in the text. A match that takes more than
    /// [`BACKTRACK_LIMIT`] steps is refused: the server's PCRE2 might still find one. A match
    /// that ends past the command's time limit fails with `MaxTimeMSExpired` ([`deadline`]).
    pub fn is_match(&self, text: &str) -> Result<bool> {
        let found = self.compiled.is_match(text);
        deadline::check()?;
        found.map_err(|_| self.exhausted())
    }

    /// The refusal of a match that took more than [`BACKTRACK_LIMIT`] steps.
    pub(crate) fn exhausted(&self) -> Error {
        Error::not_implemented(format!(
            "matching /{}/ on a text that takes more than {BACKTRACK_LIMIT} backtracking steps",
            self.pattern
        ))
    }
}

/// How many automata a translated pattern may compile to, at most. Without lookarounds, atomic
/// groups, backreferences or possessive quantifiers, it compiles to one, and so it does with
/// only a positive lookahead that ends it (what `$` becomes), which `fancy_regex` keeps with
/// the rest unless the pattern is an alternation at its top. With any other, `fancy_regex` may hand each part between (and within) them, and
/// each branch of an alternation, to the `regex` crate as an automaton of its own, each within
/// the size limit: each such construct and each `|` may add two. (An escaped character that
/// looks like one only makes the count larger.)
fn pieces(translated: &str) -> usize {
    let bytes = translated.as_bytes();
    let (mut constructs, mut branches) = (0usize, 0usize);
    // The groups open, each with whether it is a positive lookahead.
    let mut groups: Vec<bool> = Vec::new();
    let mut trailing = false;
    // A `|` outside every group makes the pattern an alternation, whose branches stay apart
    // whatever ends the last one.
    let mut alternation = false;
    let mut class = 0usize;
    let mut index = 0;
    while index < bytes.len() {
        let byte = bytes[index];
        let next = bytes.get(index + 1).copied();
        match byte {
            b'\\' => {
                if class == 0 && next.is_some_and(|next| next.is_ascii_digit() || next == b'k') {
                    constructs += 1;
                }
                index += 2;
                continue;
            }
            b'[' => class += 1,
            b']' if class > 0 => class -= 1,
            _ if class > 0 => {}
            b'(' => {
                let rest = &translated[index..];
                if ["(?=", "(?!", "(?<=", "(?<!", "(?>"].iter().any(|start| rest.starts_with(start)) {
                    constructs += 1;
                }
                groups.push(rest.starts_with("(?="));
            }
            b')' => {
                let lookahead = groups.pop().unwrap_or(false);
                trailing = lookahead && groups.is_empty() && index + 1 == bytes.len();
            }
            b'|' => {
                branches += 1;
                alternation |= groups.is_empty();
            }
            b'*' | b'+' | b'?' | b'}' if next == Some(b'+') => {
                constructs += 1;
                index += 2;
                continue;
            }
            _ => {}
        }
        index += 1;
    }
    if trailing && constructs == 1 && !alternation {
        return 3;
    }
    if constructs == 0 {
        return 1;
    }
    constructs.saturating_add(branches).saturating_mul(2).saturating_add(1)
}

/// Refuses the counts of a `{n,m}` quantifier as PCRE2 does: too big, or out of order.
fn check_counts(quantifier: &str) -> Result<(u32, Option<u32>)> {
    let inside = quantifier.trim_start_matches('{').trim_end_matches('}');
    let count = |text: &str| match text.parse::<u32>() {
        Ok(count) if count <= MAX_REPEAT => Ok(count),
        _ => Err(invalid("number too big in {} quantifier")),
    };
    let (low, high) = match inside.split_once(',') {
        None => {
            let low = count(inside)?;
            (low, Some(low))
        }
        Some((low, "")) => (count(low)?, None),
        Some((low, high)) => (count(low)?, Some(count(high)?)),
    };
    if high.is_some_and(|high| high < low) {
        return Err(invalid("numbers out of order in {} quantifier"));
    }
    Ok((low, high))
}

/// Whether a translated atom is a lookaround, which PCRE2 lets a quantifier follow.
fn is_lookaround(atom: &str) -> bool {
    ["(?=", "(?!", "(?<=", "(?<!"].iter().any(|start| atom.starts_with(start))
}

/// A quantified lookaround, without the quantifier `fancy_regex` refuses. PCRE2 obeys it once
/// when the quantifier's least count is 1 or more; when it is 0, it tries the rest of the
/// pattern with the assertion and without it, in the order the quantifier's greed says; and
/// `{0}` it never obeys. The assertion's text stays, for the numbers of its groups.
fn repeated_lookaround(atom: String, low: u32, high: Option<u32>, modifier: Option<char>) -> String {
    if high == Some(0) {
        // `(?!)` fails before the assertion runs.
        return format!("(?:(?!){atom}|)");
    }
    if low > 0 {
        return atom;
    }
    match modifier {
        Some('?') => format!("(?:|{atom})"),
        Some(_) => format!("(?>{atom}|)"),
        None => format!("(?:{atom}|)"),
    }
}

/// `Regular expression is invalid: <PCRE2's message>` (51091).
fn invalid(reason: &str) -> Error {
    Error::server(51091, format!("Regular expression is invalid: {reason}"))
}

/// PCRE2's refusal of the escapes of Perl that it does not support.
const UNSUPPORTED_ESCAPE: &str = "PCRE2 does not support \\F, \\L, \\l, \\N{name}, \\U, or \\u";

/// `\b`: a word boundary, of ASCII word characters.
fn word_boundary() -> String {
    format!("(?:(?<=[{WORD}])(?![{WORD}])|(?<![{WORD}])(?=[{WORD}]))")
}

#[derive(Clone, Copy, Debug, Default)]
struct Flags {
    caseless: bool,
    multiline: bool,
    dotall: bool,
    extended: bool,
}

/// Translates a PCRE2 pattern to `fancy_regex` syntax.
struct Translator<'a> {
    chars: Vec<char>,
    position: usize,
    flags: Flags,
    /// The capturing groups opened so far.
    groups: usize,
    /// The names of the named groups opened so far, with their numbers.
    names: Vec<(String, usize)>,
    /// The largest group number referenced before its group opened.
    forward_number: usize,
    /// The names referenced before a group of that name opened.
    forward_names: Vec<String>,
    pattern: &'a str,
    /// How deep the group being read nests.
    depth: usize,
}

impl<'a> Translator<'a> {
    fn new(pattern: &'a str, flags: Flags) -> Self {
        Translator {
            chars: pattern.chars().collect(),
            position: 0,
            flags,
            groups: 0,
            names: Vec::new(),
            forward_number: 0,
            forward_names: Vec::new(),
            pattern,
            depth: 0,
        }
    }

    fn translate(mut self) -> Result<String> {
        let output = self.alternation()?;
        if self.position < self.chars.len() {
            // Only a `)` stops the top-level alternation early.
            return Err(invalid("unmatched closing parenthesis"));
        }
        // PCRE2 resolves references once it has read the whole pattern, after every other error
        // of its syntax: a reference to a group that never opens is an error; one to a group that
        // opens later is valid, and beyond the translation.
        let named = |name: &String| self.names.iter().any(|(known, _)| known == name);
        if self.forward_number > self.groups || !self.forward_names.iter().all(named) {
            return Err(invalid("reference to non-existent subpattern"));
        }
        if self.forward_number > 0 || !self.forward_names.is_empty() {
            return Err(self.not_implemented("a reference to a group that comes later"));
        }
        Ok(output)
    }

    fn peek(&self) -> Option<char> {
        self.chars.get(self.position).copied()
    }

    fn peek_at(&self, offset: usize) -> Option<char> {
        self.chars.get(self.position + offset).copied()
    }

    fn not_implemented(&self, what: &str) -> Error {
        Error::not_implemented(format!("{what} in the regular expression /{}/", self.pattern))
    }

    /// Skips what stands for nothing: `\E`, an empty `\Q\E`, `(?#...)` comments, and white space
    /// and `#` comments in extended mode. PCRE2 applies a quantifier after them (and a `?` or `+`
    /// after its quantifier) as if they were not there.
    fn skip_invisible(&mut self) -> Result<()> {
        loop {
            match (self.peek(), self.peek_at(1), self.peek_at(2)) {
                (Some('\\'), Some('E'), _) => self.position += 2,
                (Some('\\'), Some('Q'), None) => self.position += 2,
                (Some('\\'), Some('Q'), Some('\\')) if self.peek_at(3) == Some('E') => self.position += 4,
                (Some('('), Some('?'), Some('#')) => {
                    self.position += 3;
                    loop {
                        let Some(c) = self.peek() else { return Err(invalid("missing ) at end of (?# comment")) };
                        self.position += 1;
                        if c == ')' {
                            break;
                        }
                    }
                }
                (Some(' ' | '\t' | '\n' | '\x0B' | '\x0C' | '\r'), ..) if self.flags.extended => self.position += 1,
                (Some('#'), ..) if self.flags.extended => {
                    while let Some(c) = self.peek() {
                        self.position += 1;
                        if c == '\n' {
                            break;
                        }
                    }
                }
                _ => return Ok(()),
            }
        }
    }

    /// The alternation inside a group, refused beyond PCRE2's depth of nesting.
    fn nested(&mut self) -> Result<String> {
        self.depth += 1;
        if self.depth > MAX_GROUP_DEPTH {
            return Err(invalid("parentheses are too deeply nested"));
        }
        let inner = self.alternation()?;
        self.depth -= 1;
        Ok(inner)
    }

    fn alternation(&mut self) -> Result<String> {
        // Options set inside a group last to its end, across its alternatives.
        let saved = self.flags;
        let mut branches = vec![self.sequence()?];
        while self.peek() == Some('|') {
            self.position += 1;
            branches.push(self.sequence()?);
        }
        self.flags = saved;
        Ok(branches.join("|"))
    }

    fn sequence(&mut self) -> Result<String> {
        let mut atoms: Vec<String> = Vec::new();
        loop {
            self.skip_invisible()?;
            let Some(c) = self.peek() else { break };
            if c == '|' || c == ')' {
                break;
            }
            // `[[:<:]]` and `[[:>:]]` are PCRE2's `\b(?=\w)` and `\b(?<=\w)`: a word boundary,
            // then a lookaround, which a quantifier may follow.
            if let Some(lookaround) = self.word_edge() {
                atoms.push(word_boundary());
                let atom = self.quantified(lookaround)?;
                atoms.push(atom);
                continue;
            }
            // `^`, `$`, `\A`, `\z`, `\Z`, `\b` and `\B` cannot be repeated (lookarounds can).
            let assertion =
                matches!(c, '^' | '$') || (c == '\\' && matches!(self.peek_at(1), Some('A' | 'z' | 'Z' | 'b' | 'B')));
            if let Some(atom) = self.atom()? {
                if assertion {
                    self.skip_invisible()?;
                    if self.quantifier_follows() {
                        return Err(invalid("quantifier does not follow a repeatable item"));
                    }
                    atoms.push(atom);
                } else {
                    let atom = self.quantified(atom)?;
                    atoms.push(atom);
                }
            }
        }
        Ok(atoms.concat())
    }

    /// One atom, or `None` for what emits nothing (an option setting, a comment, `\E`).
    fn atom(&mut self) -> Result<Option<String>> {
        let c = self.peek().unwrap_or_default();
        self.position += 1;
        let atom = match c {
            '.' => {
                if self.flags.dotall {
                    "(?s:.)".to_owned()
                } else {
                    "[^\\n]".to_owned()
                }
            }
            '^' => {
                if self.flags.multiline {
                    r"(?:\A|(?<=\n)(?!\z))".to_owned()
                } else {
                    r"\A".to_owned()
                }
            }
            '$' => {
                if self.flags.multiline {
                    r"(?=\n|\z)".to_owned()
                } else {
                    r"(?=\n?\z)".to_owned()
                }
            }
            '[' => {
                // What reads as a POSIX class is one only inside a class.
                if self.posix_syntax(self.position).is_some() {
                    return Err(invalid(if self.peek() == Some(':') {
                        "POSIX named classes are supported only within a class"
                    } else {
                        "POSIX collating elements are not supported"
                    }));
                }
                self.class()?
            }
            '(' => return self.group(),
            '\\' => return self.escape(),
            '*' | '+' | '?' => return Err(invalid("quantifier does not follow a repeatable item")),
            '{' if self.counted_quantifier_at(self.position - 1).is_some() => {
                return Err(invalid("quantifier does not follow a repeatable item"));
            }
            other => self.literal(other),
        };
        Ok(Some(atom))
    }

    /// `[[:<:]]` (start of a word) or `[[:>:]]` (end of a word) where the translation stands: skips
    /// it and returns the lookaround that follows its word boundary.
    fn word_edge(&mut self) -> Option<String> {
        let edge: String = self.chars.get(self.position..self.position + 7)?.iter().collect();
        let lookaround = match edge.as_str() {
            "[[:<:]]" => format!("(?=[{WORD}])"),
            "[[:>:]]" => format!("(?<=[{WORD}])"),
            _ => return None,
        };
        self.position += 7;
        Some(lookaround)
    }

    /// PCRE2's `check_posix_syntax`: whether a `[` followed at `start` by `:`, `.` or `=` reads as
    /// a POSIX class (or collating element), and where its closing `:` (or `.`, `=`) stands. The
    /// name ends at the first `:]`, unless a `]` (not escaped) or another `[:` comes first.
    fn posix_syntax(&self, start: usize) -> Option<usize> {
        let terminator = *self.chars.get(start)?;
        if !matches!(terminator, ':' | '.' | '=') {
            return None;
        }
        let mut index = start + 1;
        while index + 1 < self.chars.len() {
            let (c, next) = (self.chars[index], self.chars[index + 1]);
            if c == '\\' && matches!(next, ']' | '\\') {
                index += 1;
            } else if (c == '[' && next == terminator) || c == ']' {
                return None;
            } else if c == terminator && next == ']' {
                return Some(index);
            }
            index += 1;
        }
        None
    }

    /// A literal character, with the case-insensitivity in force.
    fn literal(&self, c: char) -> String {
        let escaped = fancy_escape(c);
        if self.flags.caseless && c.to_lowercase().ne(c.to_uppercase()) { format!("(?i:{escaped})") } else { escaped }
    }

    /// Whether a quantifier comes next.
    fn quantifier_follows(&self) -> bool {
        match self.peek() {
            Some('*' | '+' | '?') => true,
            Some('{') => self.counted_quantifier_at(self.position).is_some(),
            _ => false,
        }
    }

    /// Applies a quantifier, if one follows.
    fn quantified(&mut self, atom: String) -> Result<String> {
        self.skip_invisible()?;
        let (quantifier, low, high) = match self.peek() {
            Some(c @ ('*' | '+' | '?')) => {
                self.position += 1;
                (c.to_string(), u32::from(c == '+'), if c == '?' { Some(1) } else { None })
            }
            Some('{') => match self.counted_quantifier_at(self.position) {
                Some((text, length)) => {
                    let (low, high) = check_counts(&text)?;
                    self.position += length;
                    (text, low, high)
                }
                None => return Ok(atom),
            },
            _ => return Ok(atom),
        };
        self.skip_invisible()?;
        let modifier = match self.peek() {
            Some(c @ ('?' | '+')) => {
                self.position += 1;
                Some(c)
            }
            _ => None,
        };
        if modifier.is_none() && self.quantifier_follows() {
            return Err(invalid("quantifier does not follow a repeatable item"));
        }
        if is_lookaround(&atom) {
            return Ok(repeated_lookaround(atom, low, high, modifier));
        }
        Ok(match modifier {
            Some('?') => format!("{atom}{quantifier}?"),
            Some(_) => format!("(?>{atom}{quantifier})"),
            None => format!("{atom}{quantifier}"),
        })
    }

    /// A `{n}`, `{n,}` or `{n,m}` quantifier at `start`: its translation and length in characters.
    fn counted_quantifier_at(&self, start: usize) -> Option<(String, usize)> {
        if self.chars.get(start) != Some(&'{') {
            return None;
        }
        let close = self.chars[start..].iter().position(|c| *c == '}')?;
        let inside: String = self.chars[start + 1..start + close].iter().collect();
        let inside = inside.as_str();
        let (low, high) = match inside.split_once(',') {
            Some((low, high)) => (low, Some(high)),
            None => (inside, None),
        };
        if low.is_empty() || !low.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        if let Some(high) = high
            && !high.bytes().all(|b| b.is_ascii_digit())
        {
            return None;
        }
        let length = inside.chars().count() + 2;
        Some((format!("{{{inside}}}"), length))
    }

    fn group(&mut self) -> Result<Option<String>> {
        if self.peek() == Some('*') {
            return Err(self.not_implemented("a backtracking control verb"));
        }
        if self.peek() != Some('?') {
            self.groups += 1;
            let inner = self.nested()?;
            self.close_group()?;
            return Ok(Some(format!("({inner})")));
        }
        self.position += 1;
        let opener = match self.peek() {
            Some(':') => {
                self.position += 1;
                "(?:"
            }
            Some('=') => {
                self.position += 1;
                "(?="
            }
            Some('!') => {
                self.position += 1;
                "(?!"
            }
            Some('>') => {
                self.position += 1;
                "(?>"
            }
            Some('#') => {
                while let Some(c) = self.peek() {
                    self.position += 1;
                    if c == ')' {
                        return Ok(None);
                    }
                }
                return Err(invalid("missing ) at end of (?# comment"));
            }
            Some('<') if matches!(self.peek_at(1), Some('=' | '!')) => {
                let negative = self.peek_at(1) == Some('!');
                self.position += 2;
                if negative { "(?<!" } else { "(?<=" }
            }
            Some('<') | Some('\'') | Some('P') => {
                let close = match self.peek() {
                    Some('<') => '>',
                    Some('\'') => '\'',
                    _ => {
                        // (?P<name>...), (?P=name), (?P>name)
                        match self.peek_at(1) {
                            Some('<') => {
                                self.position += 1;
                                '>'
                            }
                            Some('=') => {
                                self.position += 2;
                                let name = self.read_name(')')?;
                                return Ok(Some(self.named_reference(name)));
                            }
                            Some('>') => return Err(self.not_implemented("a subroutine call")),
                            None => return Err(invalid("missing closing parenthesis")),
                            Some(_) => return Err(invalid("unrecognized character after (?P")),
                        }
                    }
                };
                self.position += 1;
                let name = self.read_name(close)?;
                if self.names.iter().any(|(known, _)| *known == name) {
                    return Err(invalid("two named subpatterns have the same name (PCRE2_DUPNAMES not set)"));
                }
                self.groups += 1;
                self.names.push((name, self.groups));
                let inner = self.nested()?;
                self.close_group()?;
                // The name matters to references only, which the translation makes by number.
                return Ok(Some(format!("({inner})")));
            }
            Some('|') => return Err(self.not_implemented("a branch reset group")),
            Some('(') => return Err(self.not_implemented("a conditional group")),
            Some('R' | '&' | '+' | '0'..='9') => return Err(self.not_implemented("a recursion")),
            Some('-' | 'i' | 'm' | 's' | 'x' | '^' | 'n' | 'U' | 'J') => {
                return self.option_setting();
            }
            Some('C') => return Err(self.not_implemented("a callout")),
            _ => return Err(invalid("unrecognized character after (? or (?-")),
        };
        let inner = self.nested()?;
        self.close_group()?;
        Ok(Some(format!("{opener}{inner})")))
    }

    fn close_group(&mut self) -> Result<()> {
        if self.peek() == Some(')') {
            self.position += 1;
            Ok(())
        } else {
            Err(invalid("missing closing parenthesis"))
        }
    }

    /// A group name that ends at `close` (PCRE2's `read_name` in UTF mode): letters and decimal
    /// digits (Unicode's) and underscores, not starting with a digit, of at most 32 bytes.
    fn read_name(&mut self, close: char) -> Result<String> {
        let Some(first) = self.peek() else { return Err(invalid("subpattern name expected")) };
        if is_decimal_digit(first) {
            return Err(invalid("subpattern name must start with a non-digit"));
        }
        let mut name = String::new();
        while let Some(c) = self.peek().filter(|c| *c == '_' || is_letter_or_digit(*c)) {
            name.push(c);
            self.position += 1;
        }
        if name.len() > MAX_NAME_LENGTH {
            return Err(invalid("subpattern name is too long (maximum 32 code units)"));
        }
        if name.is_empty() {
            return Err(invalid("subpattern name expected"));
        }
        if self.peek() != Some(close) {
            return Err(invalid("syntax error in subpattern name (missing terminator?)"));
        }
        self.position += 1;
        Ok(name)
    }

    /// A reference to a named group: to the group of that number, or, when no such group has
    /// opened yet, to one that may come later (see [`Translator::translate`]).
    fn named_reference(&mut self, name: String) -> String {
        match self.names.iter().find(|(known, _)| *known == name) {
            Some((_, number)) => self.back_reference(format!("\\{number}")),
            None => {
                self.forward_names.push(name);
                String::new()
            }
        }
    }

    /// A reference to the group of `number` (at least 1): see [`Translator::named_reference`].
    fn numbered_reference(&mut self, number: usize) -> String {
        if number <= self.groups {
            self.back_reference(format!("\\{number}"))
        } else {
            self.forward_number = self.forward_number.max(number);
            String::new()
        }
    }

    /// A back-reference, matched without case when `i` is in force where it stands (as PCRE2
    /// matches it; `fancy_regex` takes the option from around the reference), and in a group of
    /// its own, so that no digit after it reads as part of its number.
    fn back_reference(&self, reference: String) -> String {
        if self.flags.caseless { format!("(?i:{reference})") } else { format!("(?:{reference})") }
    }

    /// `(?imsx-imsx)` or `(?imsx-imsx:...)`.
    fn option_setting(&mut self) -> Result<Option<String>> {
        let mut flags = self.flags;
        let mut negate = false;
        if self.peek() == Some('^') {
            self.position += 1;
            flags = Flags::default();
        }
        loop {
            match self.peek() {
                Some('-') if !negate => negate = true,
                Some('i') => flags.caseless = !negate,
                Some('m') => flags.multiline = !negate,
                Some('s') => flags.dotall = !negate,
                Some('x') => {
                    if !negate && self.peek_at(1) == Some('x') {
                        return Err(self.not_implemented("the xx option"));
                    }
                    flags.extended = !negate;
                }
                Some('n' | 'U' | 'J') => return Err(self.not_implemented("the n, U and J options")),
                Some(')') => {
                    self.position += 1;
                    self.flags = flags;
                    return Ok(None);
                }
                Some(':') => {
                    self.position += 1;
                    let saved = self.flags;
                    self.flags = flags;
                    let inner = self.nested()?;
                    self.flags = saved;
                    self.close_group()?;
                    return Ok(Some(format!("(?:{inner})")));
                }
                None => return Err(invalid("missing closing parenthesis")),
                _ => return Err(invalid("unrecognized character after (? or (?-")),
            }
            self.position += 1;
        }
    }

    fn escape(&mut self) -> Result<Option<String>> {
        let Some(c) = self.peek() else { return Err(invalid("\\ at end of pattern")) };
        self.position += 1;
        let atom = match c {
            'd' => "[0-9]".to_owned(),
            'D' => "[^0-9]".to_owned(),
            'w' => format!("[{WORD}]"),
            'W' => format!("[^{WORD}]"),
            's' => format!("[{SPACE}]"),
            'S' => format!("[^{SPACE}]"),
            'h' => format!("[{HSPACE}]"),
            'H' => format!("[^{HSPACE}]"),
            'v' => format!("[{VSPACE}]"),
            'V' => format!("[^{VSPACE}]"),
            'N' => {
                if self.peek() == Some('{') {
                    if self.peek_at(1) == Some('U') && self.peek_at(2) == Some('+') {
                        self.position += 3;
                        let c = self.braced_code_point(16)?;
                        return Ok(Some(self.literal(c)));
                    }
                    // `\N` takes a counted quantifier, but no name.
                    if self.counted_quantifier_at(self.position).is_none() {
                        return Err(invalid(UNSUPPORTED_ESCAPE));
                    }
                }
                "[^\\n]".to_owned()
            }
            'R' => r"(?:\r\n|[\n\x0B\x0C\r\x{85}\x{2028}\x{2029}])".to_owned(),
            'b' => word_boundary(),
            'B' => format!("(?:(?<=[{WORD}])(?=[{WORD}])|(?<![{WORD}])(?![{WORD}]))"),
            'A' => r"\A".to_owned(),
            'z' => r"\z".to_owned(),
            'Z' => r"(?=\n?\z)".to_owned(),
            'G' => return Err(self.not_implemented("\\G")),
            'K' => return Err(self.not_implemented("\\K")),
            'X' => return Err(self.not_implemented("\\X")),
            'C' => return Err(self.not_implemented("\\C")),
            'Q' => {
                let mut literal = String::new();
                while let Some(c) = self.peek() {
                    if c == '\\' && self.peek_at(1) == Some('E') {
                        self.position += 2;
                        break;
                    }
                    self.position += 1;
                    literal.push_str(&self.literal(c));
                }
                // The characters stay separate atoms: a quantifier after \Q...\E applies to the
                // last one only, as in PCRE2.
                return Ok(if literal.is_empty() { None } else { Some(literal) });
            }
            'E' => return Ok(None),
            'p' | 'P' => match self.property(c == 'P')? {
                Some(items) => format!("[{items}]"),
                // `\P{Any}`: no character.
                None => r"[^\s\S]".to_owned(),
            },
            'g' => self.g_reference()?,
            'k' => {
                let close = match self.peek() {
                    Some('<') => '>',
                    Some('\'') => '\'',
                    Some('{') => '}',
                    _ => return Err(invalid("\\k is not followed by a braced, angle-bracketed, or quoted name")),
                };
                self.position += 1;
                let name = self.read_name(close)?;
                self.named_reference(name)
            }
            '1'..='9' => {
                // A back-reference when the number is below 10, starts with 8 or 9, or names a
                // group already opened; else up to three octal digits.
                let start = self.position - 1;
                let digits = self.digits_from(c);
                match digits.parse::<usize>() {
                    Ok(number) if number <= MAX_GROUP_NUMBER && (number < 10 || c >= '8' || number <= self.groups) => {
                        self.numbered_reference(number)
                    }
                    // Only a number too big for a group gets here with an 8 or a 9.
                    _ if c >= '8' => return Err(invalid("subpattern number is too big")),
                    _ => {
                        self.position = start;
                        let mut value = 0;
                        while let Some(digit) =
                            self.peek().filter(|_| self.position < start + 3).and_then(|d| d.to_digit(8))
                        {
                            value = value * 8 + digit;
                            self.position += 1;
                        }
                        self.code_point(value)?
                    }
                }
            }
            _ => {
                let character = self.escaped_character(c)?;
                self.literal(character)
            }
        };
        Ok(Some(atom))
    }

    fn digits_from(&mut self, first: char) -> String {
        let mut digits = first.to_string();
        while let Some(c) = self.peek().filter(char::is_ascii_digit) {
            digits.push(c);
            self.position += 1;
        }
        digits
    }

    fn code_point(&self, value: u32) -> Result<String> {
        let c = char::from_u32(value)
            .ok_or_else(|| invalid("character code point value in \\x{} or \\o{} is too large"))?;
        Ok(self.literal(c))
    }

    /// `\gN`, `\g{N}` (`N` may be relative: `-1` is the last group opened, `+1` the next one) or
    /// `\g{name}`: a back-reference. `\g<...>` and `\g'...'` are subroutine calls.
    fn g_reference(&mut self) -> Result<String> {
        const NOT_FOLLOWED: &str =
            "\\g is not followed by a braced, angle-bracketed, or quoted name/number or by a plain number";
        let number = match self.peek() {
            Some('<' | '\'') => return Err(self.not_implemented("a subroutine call")),
            Some('{') => {
                self.position += 1;
                match self.group_number()? {
                    Some(number) => {
                        if self.peek() != Some('}') {
                            return Err(invalid(NOT_FOLLOWED));
                        }
                        self.position += 1;
                        number
                    }
                    None => {
                        let name = self.read_name('}')?;
                        return Ok(self.named_reference(name));
                    }
                }
            }
            _ => self.group_number()?.ok_or_else(|| invalid(NOT_FOLLOWED))?,
        };
        if number == 0 {
            return Err(invalid("reference to non-existent subpattern"));
        }
        Ok(self.numbered_reference(number))
    }

    /// A group number, absolute or relative (PCRE2's `read_number` with a sign allowed), or `None`
    /// when no digit follows the sign.
    fn group_number(&mut self) -> Result<Option<usize>> {
        let sign = match self.peek() {
            Some(sign @ ('+' | '-')) => Some(sign),
            _ => None,
        };
        let start = self.position + usize::from(sign.is_some());
        if !self.chars.get(start).is_some_and(char::is_ascii_digit) {
            return Ok(None);
        }
        self.position = start;
        let most = if sign == Some('+') { MAX_GROUP_NUMBER.saturating_sub(self.groups) } else { MAX_GROUP_NUMBER };
        let mut number = 0usize;
        while let Some(digit) = self.peek().and_then(|c| c.to_digit(10)) {
            number = number * 10 + digit as usize;
            if number > most {
                return Err(invalid("subpattern number is too big"));
            }
            self.position += 1;
        }
        Ok(Some(match sign {
            None => number,
            Some(_) if number == 0 => return Err(invalid("a relative value of zero is not allowed")),
            Some('+') => self.groups + number,
            Some(_) if number > self.groups => return Err(invalid("reference to non-existent subpattern")),
            Some(_) => self.groups + 1 - number,
        }))
    }

    /// The character of `\x{...}`, `\o{...}` or `\N{U+...}`, whose digits (of `radix`) start where
    /// the translation stands, closed by a brace.
    fn braced_code_point(&mut self, radix: u32) -> Result<char> {
        if matches!(self.peek(), None | Some('}')) {
            return Err(invalid("digits missing in \\x{} or \\o{} or \\N{U+}"));
        }
        let mut value = 0u32;
        let mut too_large = false;
        while let Some(digit) = self.peek().and_then(|c| c.to_digit(radix)) {
            self.position += 1;
            if !too_large {
                value = value * radix + digit;
                too_large = value > 0x10_FFFF;
            }
        }
        if too_large {
            return Err(invalid("character code point value in \\x{} or \\o{} is too large"));
        }
        if self.peek() != Some('}') {
            return Err(invalid(if radix == 16 {
                "non-hex character in \\x{} (closing brace missing?)"
            } else {
                "non-octal character in \\o{} (closing brace missing?)"
            }));
        }
        self.position += 1;
        char::from_u32(value).ok_or_else(|| invalid("disallowed Unicode code point (>= 0xd800 && <= 0xdfff)"))
    }

    /// `\p{..}`, `\pL`, `\P{..}`: what it stands for inside a class, or `None` for `\P{Any}`,
    /// which stands for no character.
    fn property(&mut self, negated: bool) -> Result<Option<String>> {
        let name = match self.peek() {
            Some('{') => {
                self.position += 1;
                let mut name = String::new();
                loop {
                    match self.peek() {
                        Some('}') => {
                            self.position += 1;
                            break;
                        }
                        Some(c) => {
                            name.push(c);
                            self.position += 1;
                        }
                        None => return Err(invalid("malformed \\P or \\p sequence")),
                    }
                }
                name
            }
            Some(c) => {
                self.position += 1;
                c.to_string()
            }
            None => return Err(invalid("malformed \\P or \\p sequence")),
        };
        let (negated, name) = match name.strip_prefix('^') {
            Some(rest) => (!negated, rest.to_owned()),
            None => (negated, name),
        };
        if name == "Any" {
            return Ok(if negated { None } else { Some(r"\s\S".to_owned()) });
        }
        if name.contains('&') || name.starts_with('X') || name.contains('=') || name.contains(':') {
            return Err(self.not_implemented(&format!("the property \\p{{{name}}}")));
        }
        // Unknown names: refused by the compilation, as unsupported rather than guessed. The `i`
        // option does not apply: `\p{Lu}` matches only upper case letters, as in PCRE2.
        Ok(Some(format!("\\{}{{{name}}}", if negated { 'P' } else { 'p' })))
    }

    /// The character an escape outside a class stands for.
    fn escaped_character(&mut self, c: char) -> Result<char> {
        Ok(match c {
            'n' => '\n',
            't' => '\t',
            'r' => '\r',
            'f' => '\x0C',
            'e' => '\x1B',
            'a' => '\x07',
            '0' => {
                let mut octal = String::new();
                while octal.len() < 2 {
                    match self.peek() {
                        Some(d @ '0'..='7') => {
                            octal.push(d);
                            self.position += 1;
                        }
                        _ => break,
                    }
                }
                char::from_u32(u32::from_str_radix(if octal.is_empty() { "0" } else { &octal }, 8).unwrap_or(0))
                    .unwrap_or('\0')
            }
            'o' => {
                if self.peek() != Some('{') {
                    return Err(invalid("missing opening brace after \\o"));
                }
                self.position += 1;
                self.braced_code_point(8)?
            }
            'x' => {
                if self.peek() == Some('{') {
                    self.position += 1;
                    self.braced_code_point(16)?
                } else {
                    let mut hex = String::new();
                    while hex.len() < 2 {
                        match self.peek() {
                            Some(d) if d.is_ascii_hexdigit() => {
                                hex.push(d);
                                self.position += 1;
                            }
                            _ => break,
                        }
                    }
                    char::from_u32(u32::from_str_radix(if hex.is_empty() { "0" } else { &hex }, 16).unwrap_or(0))
                        .unwrap_or('\0')
                }
            }
            'c' => {
                let Some(control) = self.peek() else { return Err(invalid("\\c at end of pattern")) };
                if !control.is_ascii() {
                    return Err(invalid("\\c must be followed by a printable ASCII character"));
                }
                self.position += 1;
                char::from(control.to_ascii_uppercase() as u8 ^ 0x40)
            }
            'F' | 'L' | 'l' | 'U' | 'u' => return Err(invalid(UNSUPPORTED_ESCAPE)),
            c if c.is_ascii_alphanumeric() => return Err(invalid("unrecognized character follows \\")),
            other => other,
        })
    }

    /// A character class `[...]`.
    fn class(&mut self) -> Result<String> {
        let mut negated = false;
        if self.peek() == Some('^') {
            negated = true;
            self.position += 1;
        }
        // What the `i` option applies to, and the Unicode properties, which it leaves alone.
        let mut items = String::new();
        let mut properties = String::new();
        let mut first = true;
        loop {
            let Some(c) = self.peek() else { return Err(invalid("missing terminating ] for character class")) };
            if c == ']' && !first {
                self.position += 1;
                break;
            }
            first = false;
            // POSIX classes: [:alpha:], [:^alpha:].
            if c == '['
                && let Some(end) = self.posix_syntax(self.position + 1)
            {
                items.push_str(&self.posix_class(end)?);
                self.refuse_range_after_a_class()?;
                continue;
            }
            let start = self.class_atom()?;
            // A range?
            if self.peek() == Some('-') && self.peek_at(1).is_some_and(|c| c != ']') {
                let ClassAtom::Char(low) = start else {
                    // `[\d-z]`: a hyphen after a class ends the class or is refused.
                    return Err(invalid("invalid range in character class"));
                };
                self.position += 1;
                if self.peek() == Some('[') && self.posix_syntax(self.position + 1).is_some() {
                    // `[a-[:digit:]]`
                    return Err(invalid("invalid range in character class"));
                }
                match self.class_atom()? {
                    ClassAtom::Char(high) => {
                        if high < low {
                            return Err(invalid("range out of order in character class"));
                        }
                        items.push_str(&format!("{}-{}", class_escape(low), class_escape(high)));
                        continue;
                    }
                    // `[a-\d]`: PCRE2 refuses a class as a range end.
                    ClassAtom::Set(_) | ClassAtom::Property(_) => {
                        return Err(invalid("invalid range in character class"));
                    }
                }
            }
            match start {
                ClassAtom::Char(c) => items.push_str(&class_escape(c)),
                ClassAtom::Set(set) => items.push_str(&set),
                ClassAtom::Property(Some(property)) => properties.push_str(&property),
                ClassAtom::Property(None) => {}
            }
        }
        Ok(self.class_of(negated, &items, &properties))
    }

    /// A class of `items`, which the `i` option applies to, and `properties`, which it does not.
    fn class_of(&self, negated: bool, items: &str, properties: &str) -> String {
        let negation = if negated { "^" } else { "" };
        if !self.flags.caseless || items.is_empty() {
            return match format!("{items}{properties}") {
                // Only `\P{Any}`: no character, or any with `^`.
                all if all.is_empty() => if negated { r"[\s\S]" } else { r"[^\s\S]" }.to_owned(),
                all => format!("[{negation}{all}]"),
            };
        }
        match (negated, properties.is_empty()) {
            (_, true) => format!("(?i:[{negation}{items}])"),
            (false, false) => format!("(?:(?i:[{items}])|[{properties}])"),
            (true, false) => format!("(?:(?!(?i:[{items}]))[^{properties}])"),
        }
    }

    /// The POSIX class `[:name:]` or `[:^name:]` where the translation stands, whose closing `:`
    /// stands at `end` (see [`Translator::posix_syntax`]).
    fn posix_class(&mut self, end: usize) -> Result<String> {
        if self.peek_at(1) != Some(':') {
            return Err(invalid("POSIX collating elements are not supported"));
        }
        let name: String = self.chars[self.position + 2..end].iter().collect();
        let (negated, bare) = match name.strip_prefix('^') {
            Some(bare) => (true, bare),
            None => (false, name.as_str()),
        };
        let known = [
            "alnum", "alpha", "ascii", "blank", "cntrl", "digit", "graph", "lower", "print", "punct", "space", "upper",
            "word", "xdigit",
        ];
        if !known.contains(&bare) {
            return Err(invalid("unknown POSIX class name"));
        }
        self.position = end + 2;
        Ok(format!("[[:{}{bare}:]]", if negated { "^" } else { "" }))
    }

    /// Refuses a hyphen after a class in a class (`[\d-z]`, `[[:digit:]-z]`) unless it ends the
    /// class: PCRE2 takes it for a range that cannot be.
    fn refuse_range_after_a_class(&self) -> Result<()> {
        if self.peek() == Some('-') && self.peek_at(1).is_some_and(|c| c != ']') {
            return Err(invalid("invalid range in character class"));
        }
        Ok(())
    }

    fn class_atom(&mut self) -> Result<ClassAtom> {
        let c = self.peek().unwrap_or_default();
        self.position += 1;
        if c != '\\' {
            return Ok(ClassAtom::Char(c));
        }
        let Some(e) = self.peek() else { return Err(invalid("\\ at end of pattern")) };
        self.position += 1;
        Ok(match e {
            'd' => ClassAtom::Set("0-9".to_owned()),
            'D' => ClassAtom::Set("[^0-9]".to_owned()),
            'w' => ClassAtom::Set(WORD.to_owned()),
            'W' => ClassAtom::Set(format!("[^{WORD}]")),
            's' => ClassAtom::Set(SPACE.to_owned()),
            'S' => ClassAtom::Set(format!("[^{SPACE}]")),
            'h' => ClassAtom::Set(HSPACE.to_owned()),
            'H' => ClassAtom::Set(format!("[^{HSPACE}]")),
            'v' => ClassAtom::Set(VSPACE.to_owned()),
            'V' => ClassAtom::Set(format!("[^{VSPACE}]")),
            'p' | 'P' => ClassAtom::Property(self.property(e == 'P')?),
            'b' => ClassAtom::Char('\x08'),
            // Literals in a class.
            'g' | '8' | '9' => ClassAtom::Char(e),
            'Q' | 'E' => return Err(self.not_implemented("\\Q...\\E inside a character class")),
            'N' => {
                if self.peek() == Some('{') && self.peek_at(1) == Some('U') && self.peek_at(2) == Some('+') {
                    self.position += 3;
                    ClassAtom::Char(self.braced_code_point(16)?)
                } else if self.peek() == Some('{') && self.counted_quantifier_at(self.position).is_none() {
                    return Err(invalid(UNSUPPORTED_ESCAPE));
                } else {
                    return Err(invalid("\\N is not supported in a class"));
                }
            }
            'R' | 'X' | 'B' | 'A' | 'z' | 'Z' | 'G' | 'K' | 'k' | 'C' => {
                return Err(invalid("escape sequence is invalid in character class"));
            }
            '1'..='7' => {
                let mut octal = e.to_string();
                while octal.len() < 3 {
                    match self.peek() {
                        Some(d @ '0'..='7') => {
                            octal.push(d);
                            self.position += 1;
                        }
                        _ => break,
                    }
                }
                ClassAtom::Char(char::from_u32(u32::from_str_radix(&octal, 8).unwrap_or(0)).unwrap_or('\0'))
            }
            other => ClassAtom::Char(self.escaped_character(other)?),
        })
    }
}

enum ClassAtom {
    Char(char),
    Set(String),
    /// A Unicode property: its class items, or `None` for `\P{Any}`.
    Property(Option<String>),
}

/// A character escaped for `fancy_regex`, inside a class or not.
fn fancy_escape(c: char) -> String {
    if c.is_ascii_alphanumeric() || c == '_' || (!c.is_ascii() && !c.is_whitespace()) {
        c.to_string()
    } else if c.is_ascii_graphic() && !matches!(c, '<' | '>') {
        format!("\\{c}")
    } else {
        // `\<` and `\>` are word boundaries in `fancy_regex`: those are written by their code.
        format!("\\x{{{:X}}}", u32::from(c))
    }
}

/// A character escaped for a class.
fn class_escape(c: char) -> String {
    fancy_escape(c)
}

/// Whether `c` is a decimal digit (Unicode's `Nd`), which a group name must not start with.
fn is_decimal_digit(c: char) -> bool {
    static DIGIT: LazyLock<fancy_regex::Regex> =
        LazyLock::new(|| fancy_regex::Regex::new(r"^\p{Nd}$").expect("a valid pattern"));
    if c.is_ascii() { c.is_ascii_digit() } else { DIGIT.is_match(c.encode_utf8(&mut [0; 4])).unwrap_or(false) }
}

/// Whether `c` is a letter (Unicode's `L`) or a decimal digit (`Nd`): what group names are made
/// of, with underscores.
fn is_letter_or_digit(c: char) -> bool {
    static WORD: LazyLock<fancy_regex::Regex> =
        LazyLock::new(|| fancy_regex::Regex::new(r"^[\p{L}\p{Nd}]$").expect("a valid pattern"));
    if c.is_ascii() { c.is_ascii_alphanumeric() } else { WORD.is_match(c.encode_utf8(&mut [0; 4])).unwrap_or(false) }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn matches(pattern: &str, options: &str, text: &str) -> bool {
        Regex::new(pattern, options).unwrap().is_match(text).unwrap()
    }

    #[test]
    fn a_pattern_counts_each_automaton_it_may_compile_to() {
        assert_eq!(pieces("abc"), 1);
        assert_eq!(pieces("a|b|c"), 1);
        assert_eq!(pieces("a(?=b)c(?!d)"), 5);
        // Each branch of an alternation may be an automaton of its own beside a lookaround, but
        // not beside only a positive lookahead that ends the pattern (what `$` becomes).
        assert_eq!(pieces("(?:a|b|(?=c))"), 7);
        assert_eq!(pieces("(?:a|b)(?!x)"), 5);
        assert_eq!(pieces("^(?:a|b|c)(?=\\n?\\z)"), 3);
        assert_eq!(pieces("^(?:a|b|c)(?=\\n|\\z)"), 3);
        // An alternation at the top keeps its branches apart, whatever ends the last.
        assert_eq!(pieces("a|b|c(?=\\n?\\z)"), 7);
        assert_eq!(pieces("(?=a)(?:a|b|c)(?=\\n?\\z)"), 9);
        // What only looks like one: escaped, or in a class.
        assert_eq!(pieces(r"\(?=a\|b[|(?=]"), 1);
        assert_eq!(pieces(r"(a)\1(?>b)c++"), 7);
        assert_eq!(pieces(r"(?<n>a)\k<n>(?<=a)(?<!b)"), 7);
    }

    #[test]
    fn classes_are_ascii() {
        assert!(matches(r"^\w+$", "", "abc_1"));
        assert!(!matches(r"^\w+$", "", "é"));
        assert!(!matches(r"\d", "", "٣"));
        assert!(matches(r"\s", "", "\x0B"));
    }

    #[test]
    fn dollar_matches_before_a_final_newline() {
        assert!(matches("a$", "", "a\n"));
        assert!(!matches("a$", "", "a\nb"));
        assert!(matches("a$", "m", "a\nb"));
        assert!(!matches("^$", "m", "a\n"));
    }

    #[test]
    fn options() {
        assert!(matches("ABC", "i", "xabcx"));
        assert!(matches("a.c", "s", "a\nc"));
        assert!(!matches("a.c", "", "a\nc"));
        assert!(matches("a b # comment\n c", "x", "abc"));
        assert_eq!(Regex::new("a", "z").unwrap_err().code(), Some(51108));
    }

    #[test]
    fn escaped_text_is_literal() {
        assert!(matches(r"a\.b\*\(", "", "a.b*("));
        assert!(matches(r"\Qa.b\E", "", "a.b"));
        assert!(!matches(r"\Qa.b\E", "", "axb"));
    }

    #[test]
    fn angle_brackets_are_literal() {
        assert!(matches("a<b", "", "a<b"));
        assert!(matches("1 > 0", "", "1 > 0"));
        assert!(matches(r"1 \< 2", "", "1 < 2"));
        assert!(matches("[<>]", "", ">"));
        assert!(!matches("a<", "", "a b"));
    }

    #[test]
    fn a_quantifier_after_a_quotation_applies_to_its_last_character() {
        assert!(matches(r"^\Qab\E+$", "", "abbb"));
        assert!(!matches(r"^\Qab\E+$", "", "abab"));
        assert!(matches(r"^\Qa\E{2}b$", "", "aab"));
        assert!(matches(r"^\Qa+", "", "a+"));
    }

    #[test]
    fn quantifiers_skip_what_stands_for_nothing() {
        assert!(matches(r"^a\Q\E+$", "", "aaa"));
        assert!(matches(r"^a(?#c)+$", "", "aaa"));
        assert!(matches(r"^a\E{2}$", "", "aa"));
        assert!(matches(r"^a +$", "x", "aaa"));
        // Lazy and possessive after a comment.
        assert!(matches(r"^a+(?#c)?$", "", "a"));
        assert!(!matches(r"^a+(?#c)+a$", "", "aa"));
        for pattern in
            [r"^\Q\E+$", r"^(?#c)+$", r"^a(?i)+$", r"^a{2}(?#c){1}b$", r"\A+a", r"a$+", r"\b*a", r"a(?m)${2}"]
        {
            let error = Regex::new(pattern, "").unwrap_err();
            assert_eq!(error.message(), "Regular expression is invalid: quantifier does not follow a repeatable item");
        }
    }

    #[test]
    fn lookarounds_take_quantifiers_as_pcre2_obeys_them() {
        // A least count of 1 or more: obeyed once.
        assert!(matches(r"^(?=a)+a", "", "ab"));
        assert!(!matches(r"^(?=b){2,5}a", "", "ab"));
        assert!(matches(r"b(?<=b)+$", "", "ab"));
        // 0: the rest is tried with the assertion and without it.
        assert!(matches(r"^(?!a)?a", "", "ab"));
        assert!(matches(r"^(?=b)*a", "", "ab"));
        assert!(matches(r"^(?=(a))?\1", "", "ab"));
        assert!(matches(r"^(?=(a))??\1", "", "ab"));
        assert!(!matches(r"^(?=(b))?\1", "", "ab"));
        assert!(matches(r"^(?=b)?+a", "", "ab"));
        // `{0}`: never obeyed, and its groups keep their numbers.
        assert!(matches(r"^(?=b){0}a", "", "ab"));
        assert!(matches(r"^(?=(b)){0}(a)\2", "", "aa"));
        // A named group is no lookbehind.
        assert!(matches(r"^(?<n>a)+$", "", "aaa"));
    }

    #[test]
    fn back_references_follow_the_i_option() {
        assert!(matches(r"(a)\1", "i", "aA"));
        assert!(matches(r"(?<n>a)\k<n>", "i", "aA"));
        assert!(matches(r"(?P<n>a)(?P=n)", "i", "aA"));
        assert!(matches(r"(a)\g{1}", "i", "aA"));
        assert!(!matches(r"(?i)(a)(?-i)\1", "", "aA"));
        assert!(!matches(r"(a)\1", "", "aA"));
    }

    #[test]
    fn groups_nest_at_most_250_deep() {
        let nested = |depth: usize| format!("{}a{}", "(".repeat(depth), ")".repeat(depth));
        assert!(matches(&nested(40), "", "a"));
        // PCRE2 takes 250 levels, `fancy_regex` fewer: refused, not answered.
        assert!(matches!(Regex::new(&nested(250), ""), Err(Error::NotImplemented { .. })));
        for depth in [251, 10_000] {
            let error = Regex::new(&nested(depth), "").unwrap_err();
            assert_eq!(error.message(), "Regular expression is invalid: parentheses are too deeply nested");
        }
        let lookaheads = format!("{}a{}", "(?=".repeat(251), ")".repeat(251));
        assert!(Regex::new(&lookaheads, "").is_err());
    }

    #[test]
    fn properties_ignore_the_i_option() {
        assert!(!matches(r"^\p{Lu}$", "i", "a"));
        assert!(matches(r"^\p{Lu}$", "i", "É"));
        assert!(matches(r"^\P{Lu}$", "i", "a"));
        assert!(!matches(r"^\P{Lu}$", "i", "A"));
        assert!(matches(r"^[a\p{Lu}]$", "i", "A"));
        assert!(matches(r"^[a\p{Lu}]$", "i", "B"));
        assert!(!matches(r"^[a\p{Lu}]$", "i", "b"));
        assert!(matches(r"^[^\p{Lu}]$", "i", "a"));
        assert!(!matches(r"^[^a\p{Lu}]$", "i", "A"));
        assert!(matches(r"^[^a\p{Lu}]$", "i", "b"));
        assert!(!matches(r"^[^a\p{Lu}]$", "i", "B"));
    }

    #[test]
    fn any_property() {
        for text in ["a", "(", "é", "\n"] {
            assert!(matches(r"^[\p{Any}]$", "", text), "{text}");
            assert!(matches(r"^\p{Any}$", "", text), "{text}");
            assert!(matches(r"^[^\P{Any}]$", "", text), "{text}");
            assert!(!matches(r"[^\p{Any}]", "", text), "{text}");
            assert!(!matches(r"[\P{Any}]", "", text), "{text}");
            assert!(!matches(r"\P{Any}", "", text), "{text}");
        }
        assert!(matches(r"^[\P{Any}a]$", "", "a"));
        assert!(!matches(r"^[\P{Any}a]$", "", "b"));
    }

    #[test]
    fn lookbehinds_of_variable_length_are_refused_as_pcre2_does() {
        // fancy-regex takes them with its `variable-lookbehinds` feature, which the build leaves out.
        for pattern in ["(?<=a+)b", "(?<=ab?)b", "(?<=a{1,2})b", r"(?<!\w*)b"] {
            assert!(Regex::new(pattern, "").is_err(), "{pattern}");
        }
        assert!(matches("(?<=a|bc)b", "", "abb"));
    }

    #[test]
    fn a_match_that_takes_too_many_steps_is_refused() {
        // `\b` runs in the backtracking engine, whose steps add up over the start positions.
        let long = format!("{} foo", "x".repeat(600_000));
        assert!(matches(r"\bfoo", "", &long));
        let catastrophic = Regex::new(r"^((?=\w)\w+)+$", "").unwrap();
        let error = catastrophic.is_match(&format!("{}!", "a".repeat(40))).unwrap_err();
        assert!(matches!(error, Error::NotImplemented { .. }), "{error}");
    }

    #[test]
    fn invalid_patterns_are_refused_with_pcres_reasons() {
        for (pattern, reason) in [
            ("(", "missing closing parenthesis"),
            (")", "unmatched closing parenthesis"),
            ("[a", "missing terminating ] for character class"),
            ("*a", "quantifier does not follow a repeatable item"),
            ("a\\", "\\ at end of pattern"),
        ] {
            let error = Regex::new(pattern, "").unwrap_err();
            assert_eq!(error.message(), format!("Regular expression is invalid: {reason}"), "{pattern}");
        }
    }

    fn refusal(pattern: &str) -> String {
        let error = Regex::new(pattern, "").unwrap_err();
        assert_eq!(error.code(), Some(51091), "{pattern}: {}", error.message());
        error.message().trim_start_matches("Regular expression is invalid: ").to_owned()
    }

    fn not_implemented(pattern: &str) -> bool {
        matches!(Regex::new(pattern, ""), Err(Error::NotImplemented { .. }))
    }

    #[test]
    fn a_hyphen_after_a_class_ends_the_class_or_is_refused() {
        for pattern in [r"[\w-.]", r"[\d-z]", r"[\p{L}-z]", r"[[:alpha:]-z]", r"[a-[:digit:]]", r"[a-\d]", r"[\d-\-]"] {
            assert_eq!(refusal(pattern), "invalid range in character class", "{pattern}");
        }
        assert!(matches(r"^[\w-]+$", "", "a-b"));
        assert!(matches(r"^[[:digit:]-]+$", "", "1-2"));
        assert!(matches(r"^[\w.-]+@", "", "a.b-c@"));
        assert_eq!(refusal(r"[\w-"), "missing terminating ] for character class");
    }

    #[test]
    fn posix_classes_stand_only_inside_classes() {
        assert_eq!(refusal("[:alpha:]+"), "POSIX named classes are supported only within a class");
        assert_eq!(refusal("[:foo:]"), "POSIX named classes are supported only within a class");
        assert_eq!(refusal("[.a.]"), "POSIX collating elements are not supported");
        assert_eq!(refusal(r"[:a\]:]"), "POSIX named classes are supported only within a class");
        // What does not read as one is a class of its characters.
        assert!(matches("^[:a]$", "", ":"));
        assert!(matches(r"^[[:a]b:]]$", "", "ab:]]"));
        assert!(matches(r"^[[:a[:digit:]]+$", "", "[:a1"));
        assert_eq!(refusal(r"[[:a\]b:]]"), "unknown POSIX class name");
        // The start and the end of a word.
        assert!(matches("[[:<:]]a", "", "b a"));
        assert!(!matches("[[:<:]]a", "", "ba"));
        assert!(matches("a[[:>:]]", "", "a-b"));
        assert!(!matches("a[[:>:]]", "", "ab"));
    }

    #[test]
    fn escapes_in_classes() {
        assert!(matches(r"^[\8\9\g]+$", "", "89g"));
        assert!(matches(r"^[\N{U+41}]$", "", "A"));
        assert_eq!(refusal(r"[\N]"), "\\N is not supported in a class");
        assert_eq!(refusal(r"[\N{2}]"), "\\N is not supported in a class");
        assert_eq!(refusal(r"[\N{x}]"), UNSUPPORTED_ESCAPE);
        assert_eq!(refusal(r"[\k]"), "escape sequence is invalid in character class");
        assert_eq!(refusal(r"[\C]"), "escape sequence is invalid in character class");
        assert_eq!(refusal(r"[\u]"), UNSUPPORTED_ESCAPE);
        assert_eq!(refusal(r"\L"), UNSUPPORTED_ESCAPE);
        assert_eq!(refusal(r"[\i]"), "unrecognized character follows \\");
    }

    #[test]
    fn braced_code_points() {
        assert!(matches(r"^\x{0041}\o{101}\N{U+41}+$", "", "AAAA"));
        assert!(matches(r"^\N{2}$", "", "ab"));
        assert_eq!(refusal(r"\x{}"), "digits missing in \\x{} or \\o{} or \\N{U+}");
        assert_eq!(refusal(r"\x{41"), "non-hex character in \\x{} (closing brace missing?)");
        assert_eq!(refusal(r"\x{ 41}"), "non-hex character in \\x{} (closing brace missing?)");
        assert_eq!(refusal(r"\x{110000}"), "character code point value in \\x{} or \\o{} is too large");
        assert_eq!(refusal(r"\x{d800}"), "disallowed Unicode code point (>= 0xd800 && <= 0xdfff)");
        assert_eq!(refusal(r"\o{154000}"), "disallowed Unicode code point (>= 0xd800 && <= 0xdfff)");
        assert_eq!(refusal(r"\o{8}"), "non-octal character in \\o{} (closing brace missing?)");
        assert_eq!(refusal(r"\N{name}"), UNSUPPORTED_ESCAPE);
        assert_eq!(refusal(r"\N{U+}"), "digits missing in \\x{} or \\o{} or \\N{U+}");
    }

    #[test]
    fn group_names() {
        assert!(matches(r"^(?<é>a)\k<é>$", "", "aa"));
        assert!(matches(&format!("^(?<{}>a)$", "n".repeat(32)), "", "a"));
        assert_eq!(
            refusal(&format!("(?<{}>a)", "n".repeat(33))),
            "subpattern name is too long (maximum 32 code units)"
        );
        assert_eq!(refusal("(?<1a-b>x)"), "subpattern name must start with a non-digit");
        assert_eq!(refusal(r"(a)\k<1>"), "subpattern name must start with a non-digit");
        assert_eq!(refusal("(?<a-b>x)"), "syntax error in subpattern name (missing terminator?)");
        assert_eq!(refusal("(?<>a)"), "subpattern name expected");
        assert_eq!(refusal("(?Px)"), "unrecognized character after (?P");
        for pattern in ["(?<n>a)(?<n>b)", "(?P<n>a)|(?P<n>b)", "(?'n'a)(?<n>b)"] {
            assert_eq!(refusal(pattern), "two named subpatterns have the same name (PCRE2_DUPNAMES not set)");
        }
        // `(?J)` allows them, beyond the translation.
        assert!(not_implemented("(?J)(?<n>a)|(?<n>b)"));
    }

    #[test]
    fn references() {
        assert!(matches(r"^(a)(b)\g{-1}$", "", "abb"));
        assert!(matches(r"^(a)(b)\g-2$", "", "aba"));
        assert!(matches(r"^(a)\g1$", "", "aa"));
        assert!(matches(r"^(?<n>a)\g{n}(?P=n)$", "", "aaa"));
        // A digit after a reference is a literal.
        assert!(matches(r"^(a)\g{1}2$", "", "aa2"));
        assert!(matches(r"^(a)\1\x32$", "", "aa2"));
        // \N that is no back-reference is octal; one that starts with 8 or 9 always is one.
        assert!(matches(r"^\101$", "", "A"));
        assert!(matches(r"^\18$", "", "\u{1}8"));
        assert!(matches(r"^\100000$", "", "@000"));
        for pattern in [r"\99999", r"\800000", r"(a)\9999999", r"\99999["] {
            assert_eq!(refusal(pattern), "subpattern number is too big", "{pattern}");
        }
        for pattern in [r"\8", r"(a)\2", r"\g{0}", r"\g0", r"\g{-1}", r"\g+1", r"\k<x>", r"(?P=x)", r"\g{x}"] {
            assert_eq!(refusal(pattern), "reference to non-existent subpattern", "{pattern}");
        }
        assert_eq!(refusal(r"(a)\g{+0}"), "a relative value of zero is not allowed");
        assert_eq!(refusal(r"(a)\g{65536}"), "subpattern number is too big");
        // Errors of the syntax come before references to groups that never open.
        assert_eq!(refusal(r"\8["), "missing terminating ] for character class");
        // References to groups that open later, and subroutine calls.
        for pattern in
            [r"\2(a)(b)", r"\g{2}(a)(b)", r"(a)\g{+1}(b)", r"\k<x>(?<x>a)", r"^(a|b)\g<1>$", r"(?<n>a)(?P>n)"]
        {
            assert!(not_implemented(pattern), "{pattern}");
        }
    }
}
