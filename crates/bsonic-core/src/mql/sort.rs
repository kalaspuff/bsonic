//! The sorts of the server's C++ standard library, so that equal elements end up where the
//! server puts them.
//!
//! The server sorts arrays (`$push` with `$sort`) and query results without a limit with
//! `std::sort`, an introsort: quicksort with a median-of-three pivot down to ranges of 16
//! elements, heapsort where the recursion gets too deep, and a final insertion sort (D. R.
//! Musser, "Introspective Sorting and Selection Algorithms", 1997). It is not stable: more than 16
//! elements can reorder elements that compare equal. Results with a limit go through a heap of
//! the best ones (`TopKSorter`), and a limit of one keeps the first best. These are the same
//! algorithms, step for step, so that they move equal elements the same way.

/// Ranges up to this length are left to the final insertion sort.
const THRESHOLD: usize = 16;

/// Sorts `items` with `less` (a strict weak order), moving equal items as the server does.
pub fn sort_by<T>(items: &mut Vec<T>, mut less: impl FnMut(&T, &T) -> bool) {
    let len = items.len();
    if len < 2 {
        return;
    }
    // Sort a permutation, then apply it: moves of indexes are cheap and exact.
    let mut order: Vec<usize> = (0..len).collect();
    {
        let mut less_index = |a: &usize, b: &usize| less(&items[*a], &items[*b]);
        introsort(&mut order, 0, len, 2 * floor_log2(len), &mut less_index);
        final_insertion_sort(&mut order, 0, len, &mut less_index);
    }
    let mut slots: Vec<Option<T>> = std::mem::take(items).into_iter().map(Some).collect();
    items.extend(order.into_iter().map(|index| slots[index].take().expect("a permutation visits each item once")));
}

/// The order in which the server's sorter returns `len` items, compared by `less` (a strict weak
/// order) in the order they arrive: a full sort without a limit (`std::stable_sort` in 7.0 when
/// `stable`, `std::sort` in 8.0), the first best item for a limit of one, and a heap of the best
/// `limit` items otherwise. Returns the indexes of the items kept, in order.
pub fn sorter_order(
    len: usize,
    limit: Option<usize>,
    stable: bool,
    mut less: impl FnMut(usize, usize) -> bool,
) -> Vec<usize> {
    let mut less_index = |a: &usize, b: &usize| less(*a, *b);
    match limit {
        None | Some(0) => {
            let mut order: Vec<usize> = (0..len).collect();
            full_sort(&mut order, stable, &mut less_index);
            order
        }
        // `LimitOneSorter`: an item replaces the best one only if it is less.
        Some(1) => {
            let mut best: Option<usize> = None;
            for index in 0..len {
                if best.is_none_or(|best| less_index(&index, &best)) {
                    best = Some(index);
                }
            }
            best.into_iter().collect()
        }
        // `TopKSorter`: a max-heap of the best `limit` items, sorted at the end.
        Some(limit) => {
            let mut heap: Vec<usize> = Vec::with_capacity(limit.min(len));
            for index in 0..len {
                if heap.len() < limit {
                    heap.push(index);
                    if heap.len() == limit {
                        make_heap(&mut heap, &mut less_index);
                    }
                    continue;
                }
                if !less_index(&index, &heap[0]) {
                    continue;
                }
                pop_heap(&mut heap, &mut less_index);
                let last = heap.len() - 1;
                heap[last] = index;
                push_heap(&mut heap, &mut less_index);
            }
            if heap.len() == limit {
                sort_heap(&mut heap, &mut less_index);
            } else {
                full_sort(&mut heap, stable, &mut less_index);
            }
            heap
        }
    }
}

/// Sorts `order` completely: `std::stable_sort` when `stable`, `std::sort` otherwise.
fn full_sort(order: &mut [usize], stable: bool, less: &mut impl FnMut(&usize, &usize) -> bool) {
    let len = order.len();
    if stable {
        order.sort_by(|a, b| {
            if less(a, b) {
                std::cmp::Ordering::Less
            } else if less(b, a) {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Equal
            }
        });
    } else if len >= 2 {
        introsort(order, 0, len, 2 * floor_log2(len), less);
        final_insertion_sort(order, 0, len, less);
    }
}

/// `std::make_heap`.
fn make_heap(v: &mut [usize], less: &mut impl FnMut(&usize, &usize) -> bool) {
    let len = v.len();
    if len < 2 {
        return;
    }
    let mut parent = (len - 2) / 2;
    loop {
        let value = v[parent];
        adjust_heap(v, 0, parent, len, value, less);
        if parent == 0 {
            return;
        }
        parent -= 1;
    }
}

/// `std::push_heap`: the last element joins the heap before it.
fn push_heap(v: &mut [usize], less: &mut impl FnMut(&usize, &usize) -> bool) {
    let Some(&value) = v.last() else { return };
    let mut hole = v.len() - 1;
    while hole > 0 {
        let parent = (hole - 1) / 2;
        if !less(&v[parent], &value) {
            break;
        }
        v[hole] = v[parent];
        hole = parent;
    }
    v[hole] = value;
}

/// `std::pop_heap`: the greatest element moves to the end, and the rest stays a heap.
fn pop_heap(v: &mut [usize], less: &mut impl FnMut(&usize, &usize) -> bool) {
    let len = v.len();
    if len > 1 {
        let last = len - 1;
        let value = v[last];
        v[last] = v[0];
        adjust_heap(v, 0, 0, last, value, less);
    }
}

/// `std::sort_heap`.
fn sort_heap(v: &mut [usize], less: &mut impl FnMut(&usize, &usize) -> bool) {
    let mut end = v.len();
    while end > 1 {
        end -= 1;
        let value = v[end];
        v[end] = v[0];
        adjust_heap(v, 0, 0, end, value, less);
    }
}

fn floor_log2(n: usize) -> usize {
    (usize::BITS - 1 - n.leading_zeros()) as usize
}

fn introsort(
    v: &mut [usize],
    first: usize,
    mut last: usize,
    mut depth: usize,
    less: &mut impl FnMut(&usize, &usize) -> bool,
) {
    while last - first > THRESHOLD {
        if depth == 0 {
            heap_sort(v, first, last, less);
            return;
        }
        depth -= 1;
        let cut = partition_around_pivot(v, first, last, less);
        introsort(v, cut, last, depth, less);
        last = cut;
    }
}

/// Moves the median of the second, middle and last elements to the front, then partitions the
/// rest around it.
fn partition_around_pivot(
    v: &mut [usize],
    first: usize,
    last: usize,
    less: &mut impl FnMut(&usize, &usize) -> bool,
) -> usize {
    let middle = first + (last - first) / 2;
    move_median_to_first(v, first, first + 1, middle, last - 1, less);
    unguarded_partition(v, first + 1, last, first, less)
}

fn move_median_to_first(
    v: &mut [usize],
    result: usize,
    a: usize,
    b: usize,
    c: usize,
    less: &mut impl FnMut(&usize, &usize) -> bool,
) {
    let median = if less(&v[a], &v[b]) {
        if less(&v[b], &v[c]) {
            b
        } else if less(&v[a], &v[c]) {
            c
        } else {
            a
        }
    } else if less(&v[a], &v[c]) {
        a
    } else if less(&v[b], &v[c]) {
        c
    } else {
        b
    };
    v.swap(result, median);
}

fn unguarded_partition(
    v: &mut [usize],
    mut first: usize,
    mut last: usize,
    pivot: usize,
    less: &mut impl FnMut(&usize, &usize) -> bool,
) -> usize {
    loop {
        while first < v.len() && less(&v[first], &v[pivot]) {
            first += 1;
        }
        last -= 1;
        while last > 0 && less(&v[pivot], &v[last]) {
            last -= 1;
        }
        if first >= last {
            return first;
        }
        v.swap(first, last);
        first += 1;
    }
}

fn final_insertion_sort(v: &mut [usize], first: usize, last: usize, less: &mut impl FnMut(&usize, &usize) -> bool) {
    if last - first > THRESHOLD {
        insertion_sort(v, first, first + THRESHOLD, less);
        for index in first + THRESHOLD..last {
            linear_insert(v, first, index, less);
        }
    } else {
        insertion_sort(v, first, last, less);
    }
}

fn insertion_sort(v: &mut [usize], first: usize, last: usize, less: &mut impl FnMut(&usize, &usize) -> bool) {
    for index in first + 1..last {
        if less(&v[index], &v[first]) {
            v[first..=index].rotate_right(1);
        } else {
            linear_insert(v, first, index, less);
        }
    }
}

/// Moves `v[index]` left past the elements greater than it. (The C++ version relies on a smaller
/// element before it; the bound only guards against comparators that are not orders.)
fn linear_insert(v: &mut [usize], first: usize, mut index: usize, less: &mut impl FnMut(&usize, &usize) -> bool) {
    let value = v[index];
    while index > first && less(&value, &v[index - 1]) {
        v[index] = v[index - 1];
        index -= 1;
    }
    v[index] = value;
}

/// Heapsort of `v[first..last]` (`std::partial_sort` of the whole range).
fn heap_sort(v: &mut [usize], first: usize, last: usize, less: &mut impl FnMut(&usize, &usize) -> bool) {
    let len = last - first;
    if len >= 2 {
        let mut parent = (len - 2) / 2;
        loop {
            let value = v[first + parent];
            adjust_heap(v, first, parent, len, value, less);
            if parent == 0 {
                break;
            }
            parent -= 1;
        }
    }
    let mut end = last;
    while end - first > 1 {
        end -= 1;
        let value = v[end];
        v[end] = v[first];
        adjust_heap(v, first, 0, end - first, value, less);
    }
}

fn adjust_heap(
    v: &mut [usize],
    first: usize,
    mut hole: usize,
    len: usize,
    value: usize,
    less: &mut impl FnMut(&usize, &usize) -> bool,
) {
    let top = hole;
    let mut second = hole;
    while second < (len - 1) / 2 {
        second = 2 * (second + 1);
        if less(&v[first + second], &v[first + second - 1]) {
            second -= 1;
        }
        v[first + hole] = v[first + second];
        hole = second;
    }
    if len & 1 == 0 && second == (len - 2) / 2 {
        second = 2 * (second + 1);
        v[first + hole] = v[first + second - 1];
        hole = second - 1;
    }
    // push_heap
    let mut parent = hole.wrapping_sub(1) / 2;
    while hole > top && less(&v[first + parent], &value) {
        v[first + hole] = v[first + parent];
        hole = parent;
        parent = hole.wrapping_sub(1) / 2;
    }
    v[first + hole] = value;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sorts_like_a_sort() {
        for len in [0_usize, 1, 2, 5, 16, 17, 40, 300] {
            let mut items: Vec<u32> = (0..len as u32).map(|i| (i * 7919 + 13) % 101).collect();
            let mut expected = items.clone();
            expected.sort_unstable();
            sort_by(&mut items, |a, b| a < b);
            assert_eq!(items, expected, "{len} items");
        }
    }

    #[test]
    fn up_to_sixteen_items_sort_stably() {
        let mut items: Vec<(u8, usize)> = (0..16).map(|i| ((i % 3) as u8, i)).collect();
        sort_by(&mut items, |a, b| a.0 < b.0);
        let mut expected = items.clone();
        expected.sort_by_key(|item| item.0);
        assert_eq!(items, expected);
    }

    #[test]
    fn a_limit_keeps_the_best_items_in_order() {
        let keys: Vec<u32> = (0..50).map(|i| (i * 37 + 11) % 23).collect();
        let mut expected: Vec<u32> = keys.clone();
        expected.sort_unstable();
        for limit in [1_usize, 2, 7, 50, 80] {
            let order = sorter_order(keys.len(), Some(limit), false, |a, b| keys[a] < keys[b]);
            let sorted: Vec<u32> = order.iter().map(|&index| keys[index]).collect();
            assert_eq!(sorted, expected[..limit.min(keys.len())], "limit {limit}");
        }
    }

    #[test]
    fn a_limit_of_one_keeps_the_first_best() {
        let keys = [3, 1, 2, 1];
        assert_eq!(sorter_order(keys.len(), Some(1), false, |a, b| keys[a] < keys[b]), vec![1]);
    }

    #[test]
    fn heapsort_takes_over_when_the_recursion_is_deep() {
        let mut order: Vec<usize> = vec![5, 3, 9, 1, 7, 2, 8, 6, 4, 0];
        let len = order.len();
        heap_sort(&mut order, 0, len, &mut |a: &usize, b: &usize| a < b);
        assert_eq!(order, (0..10).collect::<Vec<_>>());
    }
}
