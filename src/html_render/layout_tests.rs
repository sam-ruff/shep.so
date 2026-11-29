//! Table and image layout regressions for common email templates, checked
//! against the geometry browsers give the same markup.
use super::*;

struct Layout {
    width: f32,
    height: f32,
    words: HashMap<&'static str, (f32, f32)>,
}

impl Layout {
    /// Renders at a 740 pixel viewport and records where each word starts.
    fn new(html: &str, words: &[&'static str]) -> Self {
        let surface = container::Surface::new(740, 700, 1., fonts());
        let mut container = surface.clone();
        let source = document_source(&HtmlBody::new(html.into(), HashMap::new()), 14);
        let mut document = Document::from_html(&source, &mut container, None, None).unwrap();
        let _ = document.render(740.);
        let mut selection = Selection::default();
        selection.layout(&document);
        let measure = surface.0.borrow().text_measure_fn();
        let words = words
            .iter()
            .map(|&word| {
                let results = selection.find(word, true, &measure).unwrap();
                let rect = results.matches[0].rectangles[0];
                (word, (rect[0], rect[1]))
            })
            .collect();
        Self {
            width: document.width(),
            height: document.height(),
            words,
        }
    }

    fn at(&self, word: &str) -> (f32, f32) {
        self.words[word]
    }
}

#[test]
fn percentage_heights_inside_content_sized_cells_stay_auto() {
    let layout = Layout::new(
        r#"<table width="600"><tr><td>
        <table height="100%"><tr><td><table height="100%"><tr><td>Item</td></tr></table></td>
        <td style="width:100%">Title</td></tr></table>
        </td></tr></table><p>After</p>"#,
        &["After"],
    );
    assert!(layout.at("After").1 < 120., "{:?}", layout.at("After"));
    assert!(layout.height < 200.);
}

#[test]
fn authored_tables_keep_attribute_image_widths() {
    let layout = Layout::new(
        r#"<table width="600"><tr><td><table style="width:100%"><tr>
        <td><img src="https://example.test/item.webp" align="left" width="60" height="60"></td>
        <td style="width:100%">Title</td>
        </tr></table></td></tr></table>"#,
        &["Title"],
    );
    assert!(layout.at("Title").0 >= 60., "{:?}", layout.at("Title"));
}

#[test]
fn fixed_table_layout_uses_specified_widths_and_ignores_wide_content() {
    let layout = Layout::new(
        r#"<table style="table-layout:fixed;width:400px;border-collapse:collapse"><tr>
        <td style="width:25%;padding:0"><table><tr><td style="width:600px;padding:0">Alpha</td></tr></table></td>
        <td style="padding:0">Beta</td>
        </tr></table>"#,
        &["Beta"],
    );
    let (beta, _) = layout.at("Beta");
    assert!((beta - 100.).abs() < 4., "{beta}");
    assert!(layout.width <= 740.);
}

#[test]
fn fixed_table_layout_shrinks_percentages_around_fixed_columns() {
    let layout = Layout::new(
        r#"<table style="table-layout:fixed;width:415px;border-collapse:collapse"><tr>
        <td style="width:50%;padding:0">Left</td>
        <td style="width:15px;padding:0"></td>
        <td style="width:50%;padding:0">Right</td>
        </tr></table><p>Below</p>"#,
        &["Right"],
    );
    let (right, _) = layout.at("Right");
    assert!((right - 215.).abs() < 2., "{right}");
    assert!(layout.width <= 740.);
}

#[test]
fn fixed_cell_widths_shrink_an_auto_table_that_cannot_fit() {
    let layout = Layout::new(
        r#"<div style="width:150px"><table style="border-collapse:collapse"><tr>
        <td style="width:600px;padding:0">Narrow</td><td style="padding:0">Next</td>
        </tr></table></div>"#,
        &["Next"],
    );
    assert!(layout.at("Next").0 < 150., "{:?}", layout.at("Next"));
}

#[test]
fn percentage_column_fills_an_auto_width_table() {
    let layout = Layout::new(
        r#"<div style="width:560px"><table style="border-collapse:collapse"><tr>
        <td style="padding:0">Image</td>
        <td style="width:100%;padding:0">Title</td>
        <td style="white-space:nowrap;padding:0">Price</td>
        </tr></table></div>"#,
        &["Price"],
    );
    assert!(layout.at("Price").0 > 480., "{:?}", layout.at("Price"));
}

#[test]
fn plain_letters_still_fit_wide_images_to_the_reading_column() {
    let source = document_source(
        &HtmlBody::new(
            r#"<p>Hello</p><img src="https://example.test/wide.webp">"#.into(),
            HashMap::new(),
        ),
        14,
    );
    assert!(source.contains("img{max-width:100%}"));
    let authored = document_source(
        &HtmlBody::new(
            r#"<table width="600"><tr><td><img width="60"></td></tr></table>"#.into(),
            HashMap::new(),
        ),
        14,
    );
    assert!(!authored.contains("img{max-width:100%}"));
}
