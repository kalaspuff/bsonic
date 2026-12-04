//! The unstable sort of the server's C++ standard library, so that equal elements end up where
//! the server puts them.
//!
//! The server sorts arrays (`$push` with `$sort`) with `std::sort`, an introsort: quicksort with
//! a median-of-three pivot down to ranges of 16 elements, heapsort where the recursion gets too
//! deep, and a final insertion sort (D. R. Musser, "Introspective Sorting and Selection
//! Algorithms", 1997). It is not stable: arrays of more than 16 elements can reorder elements
//! that compare equal. This is the same algorithm, step for step, so that it moves equal elements
//! the same way.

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
    fn heapsort_takes_over_when_the_recursion_is_deep() {
        let mut order: Vec<usize> = vec![5, 3, 9, 1, 7, 2, 8, 6, 4, 0];
        let len = order.len();
        heap_sort(&mut order, 0, len, &mut |a: &usize, b: &usize| a < b);
        assert_eq!(order, (0..10).collect::<Vec<_>>());
    }
}
