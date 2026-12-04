//! Regular expressions as MongoDB runs them: PCRE2 in UTF mode, without Unicode properties for
//! `\d`, `\w`, `\s` and `\b` (they are ASCII), and the options `i`, `m`, `s`, `u` and `x`.
//!
//! The pattern is translated to the syntax of [`fancy_regex`], spelling out what differs: the
//! ASCII classes, `$` (which matches before a final newline), multiline `^` (which does not match
//! after a final newline), and the options, which the translation applies itself (`i` leaves
//! Unicode properties alone, as in PCRE2). Constructs that PCRE2 has and the translation does not
//! (recursion, conditionals, verbs, `\K`, relative back-references) are refused with
//! [`Error::NotImplemented`], so that no pattern is answered with a guess; so is a match that
//! takes more backtracking steps than [`BACKTRACK_LIMIT`].

use super::error::{Error, Result};

/// The longest pattern, in bytes, that MongoDB 7.0 and 8.0 accept (measured: docs/parity).
const MAX_PATTERN_LENGTH: usize = 32_764;
/// The largest count of a `{n,m}` quantifier.
const MAX_REPEAT: u32 = 65_535;
/// How deep groups nest at most (PCRE2's default `parens_nest_limit`).
const MAX_GROUP_DEPTH: usize = 250;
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

/// A compiled `$regex`.
#[derive(Clone, Debug)]
pub struct Regex {
    pattern: String,
    options: String,
    compiled: fancy_regex::Regex,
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
        let compiled = fancy_regex::RegexBuilder::new(&translated)
            .backtrack_limit(BACKTRACK_LIMIT)
            .delegate_size_limit(64 << 20)
            .build()
            .map_err(|error| Error::not_implemented(format!("the regular expression /{pattern}/ ({error})")))?;
        Ok(Regex { pattern: pattern.to_owned(), options: options.to_owned(), compiled })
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
    /// [`BACKTRACK_LIMIT`] steps is refused: the server's PCRE2 might still find one.
    pub fn is_match(&self, text: &str) -> Result<bool> {
        self.compiled.is_match(text).map_err(|_| self.exhausted())
    }

    /// The refusal of a match that took more than [`BACKTRACK_LIMIT`] steps.
    pub(crate) fn exhausted(&self) -> Error {
        Error::not_implemented(format!(
            "matching /{}/ on a text that takes more than {BACKTRACK_LIMIT} backtracking steps",
            self.pattern
        ))
    }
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
    groups: usize,
    names: Vec<String>,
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
            '[' => self.class()?,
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
                                let name = self.name_until(')')?;
                                return Ok(Some(self.named_reference(&name)?));
                            }
                            _ => return Err(self.not_implemented("a recursion")),
                        }
                    }
                };
                self.position += 1;
                let name = self.name_until(close)?;
                self.groups += 1;
                self.names.push(name.clone());
                let inner = self.nested()?;
                self.close_group()?;
                return Ok(Some(format!("(?P<{name}>{inner})")));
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

    fn name_until(&mut self, close: char) -> Result<String> {
        let mut name = String::new();
        while let Some(c) = self.peek() {
            self.position += 1;
            if c == close {
                if name.is_empty() {
                    return Err(invalid("subpattern name expected"));
                }
                if name.starts_with(|c: char| c.is_ascii_digit()) {
                    return Err(invalid("subpattern name must start with a non-digit"));
                }
                return Ok(name);
            }
            if !(c.is_ascii_alphanumeric() || c == '_') {
                return Err(invalid("syntax error in subpattern name (missing terminator?)"));
            }
            name.push(c);
        }
        Err(invalid("syntax error in subpattern name (missing terminator?)"))
    }

    fn named_reference(&self, name: &str) -> Result<String> {
        if self.names.iter().any(|known| known == name) {
            Ok(self.back_reference(format!("\\k<{name}>")))
        } else {
            Err(invalid("reference to non-existent subpattern"))
        }
    }

    /// A back-reference, matched without case when `i` is in force where it stands (as PCRE2
    /// matches it; `fancy_regex` takes the option from around the reference).
    fn back_reference(&self, reference: String) -> String {
        if self.flags.caseless { format!("(?i:{reference})") } else { reference }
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
            'N' => "[^\\n]".to_owned(),
            'R' => r"(?:\r\n|[\n\x0B\x0C\r\x{85}\x{2028}\x{2029}])".to_owned(),
            'b' => format!("(?:(?<=[{WORD}])(?![{WORD}])|(?<![{WORD}])(?=[{WORD}]))"),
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
            'g' | 'k' => self.reference(c)?,
            '1'..='9' => {
                let digits = self.digits_from(c);
                let number: usize = digits.parse().unwrap_or(usize::MAX);
                if number < 10 || number <= self.groups {
                    if number > self.groups {
                        // A forward reference: PCRE2 allows it, the translation does not.
                        return Err(self.not_implemented("a forward back-reference"));
                    }
                    self.back_reference(format!("\\{number}"))
                } else if digits.bytes().all(|b| (b'0'..=b'7').contains(&b)) {
                    // An octal escape: up to three octal digits.
                    self.position -= digits.len() - 1;
                    let octal: String = digits.chars().take(3).collect();
                    self.position += octal.len() - 1;
                    self.code_point(u32::from_str_radix(&octal, 8).unwrap_or(0))?
                } else {
                    return Err(invalid("reference to non-existent subpattern"));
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

    /// `\gN`, `\g{N}`, `\g{name}`, `\k<name>`, `\k'name'`, `\k{name}`.
    fn reference(&mut self, kind: char) -> Result<String> {
        let (open, close) = match self.peek() {
            Some('{') => ('{', '}'),
            Some('<') => ('<', '>'),
            Some('\'') => ('\'', '\''),
            Some(c) if kind == 'g' && (c.is_ascii_digit() || c == '-' || c == '+') => {
                return Err(self.not_implemented("\\g references without braces"));
            }
            _ => {
                return Err(invalid(if kind == 'g' {
                    "\\g is not followed by a braced, angle-bracketed, or quoted name/number or by a plain number"
                } else {
                    "\\k is not followed by a braced, angle-bracketed, or quoted name"
                }));
            }
        };
        let _ = open;
        self.position += 1;
        let mut name = String::new();
        while let Some(c) = self.peek() {
            self.position += 1;
            if c == close {
                break;
            }
            name.push(c);
        }
        if let Ok(number) = name.parse::<usize>() {
            if number == 0 || number > self.groups {
                return Err(self.not_implemented("a forward or relative back-reference"));
            }
            return Ok(self.back_reference(format!("\\{number}")));
        }
        if name.starts_with('-') || name.starts_with('+') {
            return Err(self.not_implemented("a relative back-reference"));
        }
        self.named_reference(&name)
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
                let digits = self.until('}')?;
                let value = u32::from_str_radix(&digits, 8)
                    .map_err(|_| invalid("non-octal character in \\o{} (closing brace missing?)"))?;
                char::from_u32(value)
                    .ok_or_else(|| invalid("character code point value in \\x{} or \\o{} is too large"))?
            }
            'x' => {
                if self.peek() == Some('{') {
                    self.position += 1;
                    let digits = self.until('}')?;
                    let value = u32::from_str_radix(&digits, 16)
                        .map_err(|_| invalid("non-hex character in \\x{} (closing brace missing?)"))?;
                    char::from_u32(value)
                        .ok_or_else(|| invalid("character code point value in \\x{} or \\o{} is too large"))?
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
            c if c.is_ascii_alphanumeric() => return Err(invalid("unrecognized character follows \\")),
            other => other,
        })
    }

    fn until(&mut self, close: char) -> Result<String> {
        let mut text = String::new();
        while let Some(c) = self.peek() {
            self.position += 1;
            if c == close {
                return Ok(text);
            }
            text.push(c);
        }
        Err(invalid("missing terminating } (closing brace)"))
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
                && matches!(self.peek_at(1), Some(':' | '.' | '='))
                && let Some(item) = self.posix_class()?
            {
                items.push_str(&item);
                continue;
            }
            let start = self.class_atom()?;
            // A range?
            if self.peek() == Some('-')
                && self.peek_at(1).is_some_and(|c| c != ']')
                && let ClassAtom::Char(low) = start
            {
                let saved = self.position;
                self.position += 1;
                match self.class_atom()? {
                    ClassAtom::Char(high) => {
                        if high < low {
                            return Err(invalid("range out of order in character class"));
                        }
                        items.push_str(&format!("{}-{}", class_escape(low), class_escape(high)));
                        continue;
                    }
                    ClassAtom::Set(_) | ClassAtom::Property(_) => {
                        // `[a-\d]`: PCRE2 refuses a class as a range end.
                        self.position = saved;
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

    fn posix_class(&mut self) -> Result<Option<String>> {
        let rest: String = self.chars[self.position..].iter().take(16).collect();
        let delimiter = rest.chars().nth(1).unwrap_or(':');
        let Some(end) = rest[2..].find(&format!("{delimiter}]")) else { return Ok(None) };
        if delimiter != ':' {
            return Err(invalid("POSIX collating elements are not supported"));
        }
        let name = &rest[2..2 + end];
        let (negated, bare) = match name.strip_prefix('^') {
            Some(bare) => (true, bare),
            None => (false, name),
        };
        let known = [
            "alnum", "alpha", "ascii", "blank", "cntrl", "digit", "graph", "lower", "print", "punct", "space", "upper",
            "word", "xdigit",
        ];
        if !known.contains(&bare) {
            return Err(invalid("unknown POSIX class name"));
        }
        self.position += 2 + end + 2;
        Ok(Some(format!("[[:{}{bare}:]]", if negated { "^" } else { "" })))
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
            'Q' | 'E' => return Err(self.not_implemented("\\Q...\\E inside a character class")),
            'N' | 'R' | 'X' | 'B' | 'A' | 'z' | 'Z' | 'G' | 'K' => {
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

#[cfg(test)]
mod tests {
    use super::*;

    fn matches(pattern: &str, options: &str, text: &str) -> bool {
        Regex::new(pattern, options).unwrap().is_match(text).unwrap()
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
}
