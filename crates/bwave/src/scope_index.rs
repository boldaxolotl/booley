//! The store's declared scope hierarchy, recorded by the load's one walk of
//! it, so listing one scope reads only that scope's direct children.

use std::collections::HashMap;

use crate::output::{ChildScope, ScopeListing, ScopeSignal};

struct Node {
    path: String,
    /// Child scopes as (name under this parent, node).
    scopes: Vec<(String, usize)>,
    /// Indices into the cache's signals, in declaration order.
    signals: Vec<usize>,
}

/// One node per declared scope plus a root for the top level.
pub struct ScopeIndex {
    /// `nodes[0]` is the root: top-level scopes and signals outside any scope.
    nodes: Vec<Node>,
    by_path: HashMap<String, usize>,
    open: Vec<usize>,
}

impl Default for ScopeIndex {
    fn default() -> Self {
        Self::new()
    }
}

impl ScopeIndex {
    pub fn new() -> Self {
        let root = Node {
            path: String::new(),
            scopes: Vec::new(),
            signals: Vec::new(),
        };
        ScopeIndex {
            nodes: vec![root],
            by_path: HashMap::new(),
            open: vec![0],
        }
    }

    fn current(&self) -> usize {
        self.open.last().copied().unwrap_or(0)
    }

    /// Open a scope under the current one. Signal names join scope names with
    /// `.`, so a scope whose path was declared before reuses that node, and
    /// the new parent lists it under its own name.
    pub fn enter(&mut self, name: &str) {
        let parent = self.current();
        let path = if parent == 0 {
            name.to_string()
        } else {
            format!("{}.{name}", self.nodes[parent].path)
        };
        let node = match self.by_path.get(&path) {
            Some(&node) => {
                let edge = (name.to_string(), node);
                if !self.nodes[parent].scopes.contains(&edge) {
                    self.nodes[parent].scopes.push(edge);
                }
                node
            }
            None => {
                let node = self.nodes.len();
                self.nodes.push(Node {
                    path: path.clone(),
                    scopes: Vec::new(),
                    signals: Vec::new(),
                });
                self.nodes[parent].scopes.push((name.to_string(), node));
                self.by_path.insert(path, node);
                node
            }
        };
        self.open.push(node);
    }

    /// Close the current scope.
    pub fn leave(&mut self) {
        if self.open.len() > 1 {
            self.open.pop();
        }
    }

    /// Record that signal `index` is declared in the current scope.
    pub fn add_signal(&mut self, index: usize) {
        let node = self.current();
        self.nodes[node].signals.push(index);
    }

    /// List `scope` (`None`: the top level): its direct child scopes and
    /// signals, each byte-ordered by name. `signal` gives a signal's stored
    /// full name and width; it is called only for that scope's own signals.
    pub fn list<'a>(
        &self,
        scope: Option<&str>,
        signal: impl Fn(usize) -> (&'a str, u32),
    ) -> Result<ScopeListing, String> {
        let node = match scope {
            None => 0,
            Some(path) => *self.by_path.get(path).ok_or_else(|| {
                format!(
                    "no scope named '{path}' in the store; list its parent to see the scopes it holds"
                )
            })?,
        };
        let node = &self.nodes[node];
        let mut scopes: Vec<ChildScope> = node
            .scopes
            .iter()
            .map(|(name, child)| {
                let child = &self.nodes[*child];
                ChildScope {
                    name: name.clone(),
                    path: child.path.clone(),
                    has_children: !child.scopes.is_empty() || !child.signals.is_empty(),
                }
            })
            .collect();
        scopes.sort_by(|a, b| a.name.cmp(&b.name));
        let mut signals: Vec<ScopeSignal> = node
            .signals
            .iter()
            .map(|&index| {
                let (name, width) = signal(index);
                ScopeSignal {
                    name: name.to_string(),
                    width,
                }
            })
            .collect();
        // The sort is stable, so a name declared twice keeps its first entry.
        signals.sort_by(|a, b| a.name.cmp(&b.name));
        signals.dedup_by(|later, first| later.name == first.name);
        Ok(ScopeListing {
            scope: scope.map(str::to_string),
            scopes,
            signals,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    #[test]
    fn listing_one_scope_reads_only_its_children() {
        let mut names: Vec<(String, u32)> = Vec::new();
        let mut index = ScopeIndex::new();
        let mut declare = |index: &mut ScopeIndex, name: &str, width: u32| {
            names.push((name.to_string(), width));
            index.add_signal(names.len() - 1);
        };
        index.enter("top");
        for n in 0..300 {
            index.enter(&format!("s{n:03}"));
            declare(&mut index, &format!("top.s{n:03}.v"), 1);
            index.enter("inner");
            declare(&mut index, &format!("top.s{n:03}.inner.b[3:0]"), 4);
            declare(&mut index, &format!("top.s{n:03}.inner.a"), 1);
            index.leave();
            index.leave();
        }
        index.enter("empty");
        index.leave();
        index.enter("s001");
        declare(&mut index, "top.s001.w", 2);
        declare(&mut index, "top.s001.v", 8);
        index.leave();
        index.leave();
        index.leave(); // no scope is open: ignored
        declare(&mut index, "loose", 1);

        let calls = Cell::new(0);
        let read = |i: usize| {
            calls.set(calls.get() + 1);
            (names[i].0.as_str(), names[i].1)
        };
        let listing = index.list(Some("top.s001"), read).unwrap();
        assert_eq!(listing.scope.as_deref(), Some("top.s001"));
        assert_eq!(
            listing.scopes,
            vec![ChildScope {
                name: "inner".into(),
                path: "top.s001.inner".into(),
                has_children: true
            }]
        );
        let signals: Vec<_> = listing
            .signals
            .iter()
            .map(|s| (&*s.name, s.width))
            .collect();
        assert_eq!(signals, [("top.s001.v", 1), ("top.s001.w", 2)]);
        assert_eq!(calls.get(), 3, "only top.s001's own signals are read");

        calls.set(0);
        let listing = index.list(Some("top"), read).unwrap();
        assert_eq!(listing.scopes.len(), 301);
        assert!(listing
            .scopes
            .iter()
            .any(|s| s.name == "empty" && !s.has_children));
        assert_eq!(calls.get(), 0, "a scope-only parent reads no signal");

        let top = index.list(None, read).unwrap();
        assert_eq!(top.scope, None);
        assert_eq!(top.scopes.len(), 1);
        assert_eq!(top.signals[0].name, "loose");

        let error = index.list(Some("top.s0"), read).unwrap_err();
        assert_eq!(
            error,
            "no scope named 'top.s0' in the store; list its parent to see the scopes it holds"
        );
        assert!(index.list(Some(""), read).is_err());
    }

    #[test]
    fn empty_index_lists_an_empty_top_level() {
        let listing = ScopeIndex::new().list(None, |_| ("", 0)).unwrap();
        assert_eq!(
            (listing.scope, listing.scopes, listing.signals),
            (None, vec![], vec![])
        );
    }

    #[test]
    fn dotted_scope_name_does_not_hide_the_nested_scope() {
        let mut index = ScopeIndex::new();
        index.enter("top");
        index.enter("a.b");
        index.add_signal(0);
        index.leave();
        index.enter("a");
        index.enter("b");
        index.add_signal(1);
        for _ in 0..3 {
            index.leave();
        }
        let names = |scope| {
            let listing = index.list(Some(scope), |i| (["x", "y"][i], 1)).unwrap();
            let scopes: Vec<_> = listing
                .scopes
                .iter()
                .map(|s| (s.name.clone(), s.path.clone()))
                .collect();
            (scopes, listing.signals.len())
        };
        let ab = ("a.b".to_string(), "top.a.b".to_string());
        let b = ("b".to_string(), "top.a.b".to_string());
        assert_eq!(names("top").0, [("a".to_string(), "top.a".to_string()), ab]);
        assert_eq!(names("top.a"), (vec![b], 0));
        assert_eq!(
            names("top.a.b").1,
            2,
            "equal paths share one node, as the signal names do"
        );
    }
}
