//! Strict SSE framing for the native bridge. The caller incrementally decodes UTF-8; this layer enforces a per-frame limit in normalized bytes.
use memchr::{memchr3, memchr_iter};
use pyo3::prelude::*;

fn payload(frame: &str) -> String {
    let mut data = String::new();
    let mut first = true;
    // 普通帧只需按 LF 切分；遇到其他分行符的首字节才检查完整的 Unicode 分行规则。
    let bytes = frame.as_bytes();
    let special = memchr3(b'\r', 0x0b, 0x0c, bytes).is_some()
        || memchr3(0x1c, 0x1d, 0x1e, bytes).is_some()
        || memchr::memchr2(0xc2, 0xe2, bytes).is_some();
    let append = |line: &str| {
        if let Some(value) = line.strip_prefix("data:") {
            if !first {
                data.push('\n');
            }
            first = false;
            data.push_str(value.trim_start_matches(' '));
        }
    };
    if special {
        frame
            .split([
                '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}',
                '\u{2029}',
            ])
            .for_each(append);
    } else {
        frame.split('\n').for_each(append);
    }
    data
}

#[pyclass(module = "_cliweave_stream_kernel")]
struct EventFrames {
    buffer: String,
    renormalize: bool,
    limit: usize,
}

#[pymethods]
impl EventFrames {
    #[new]
    fn new(limit: usize) -> Self {
        Self {
            buffer: String::new(),
            renormalize: false,
            limit,
        }
    }

    fn feed(&mut self, text: &str) -> Vec<Option<String>> {
        // 多重 CR 在一次 replace 后可能仍留下 CRLF；只在这种情况下重扫余帧。
        if self.renormalize {
            self.renormalize = false;
            let mut pending = std::mem::take(&mut self.buffer);
            pending.push_str(text);
            return self.feed(&pending);
        }
        let mut frames = Vec::new();
        let mut start = 0;
        for end in memchr_iter(b'\n', text.as_bytes()) {
            let part = &text[start..end];
            start = end + 1;
            // 最多允许额外的 CR 和上一行 LF；超限时先交付本块已完成的帧。
            if self.buffer.len() + part.len() > self.limit.saturating_add(2) {
                frames.push(None);
                return frames;
            }
            self.buffer.push_str(part);
            if self.buffer.ends_with('\r') {
                self.buffer.pop();
                self.renormalize |= self.buffer.ends_with('\r');
            }
            if self.buffer.ends_with('\n') {
                self.buffer.pop();
                if self.buffer.len() > self.limit {
                    frames.push(None);
                    return frames;
                }
                let data = payload(&self.buffer);
                if !data.is_empty() {
                    frames.push(Some(data));
                }
                self.buffer.clear();
                self.renormalize = false;
            } else {
                self.buffer.push('\n');
            }
        }
        let tail = &text[start..];
        if self.buffer.len() + tail.len() > self.limit {
            frames.push(None);
        } else {
            self.buffer.push_str(tail);
        }
        frames
    }

    fn incomplete(&self) -> bool {
        self.buffer
            .chars()
            .any(|c| !c.is_whitespace() && !matches!(c, '\x1c'..='\x1f'))
    }
}

#[pymodule]
fn _cliweave_stream_kernel(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<EventFrames>()
}
