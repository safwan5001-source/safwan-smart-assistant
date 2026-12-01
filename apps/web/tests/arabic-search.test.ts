import { describe, expect, it } from "vitest";
import { foldArabic, foldWithMap, highlightPieces, highlightRanges, queryTerms, termForms } from "@/lib/arabic-search";

const marked = (text: string, q: string) => highlightPieces(text, q).filter((p) => p.match).map((p) => p.text);

describe("foldArabic: the search form", () => {
  it.each([
    ["أحمد إبراهيم آدم", "احمد ابراهيم ادم"],            // alef variants
    ["على مستشفى", "علي مستشفي"],                          // alef maqsura
    ["مدرسة", "مدرسه"],                                     // ta marbuta
    ["مَدْرَسَةٌ", "مدرسه"],                                // tashkeel
    ["مــــدرسة", "مدرسه"],                                 // tatweel
    ["  كثير   من\t الفراغ ", "كثير من الفراغ"],          // white space unified, trimmed
    ["٢٠٢٦ ۱۲", "2026 12"],                                 // Arabic-Indic and Persian digits
    ["Hello WORLD", "hello world"],                         // case
    ["ا‍ب", "اب"],                                     // zero-width joiner never splits a word
  ])("%j → %j", (input, want) => expect(foldArabic(input)).toBe(want));
  it("an empty or diacritic-only string folds to nothing", () => {
    expect(foldArabic("")).toBe("");
    expect(foldArabic("َُ")).toBe("");
  });
});

describe("foldWithMap: every folded unit knows where it came from", () => {
  it("maps back to the original offsets across dropped marks and collapsed spaces", () => {
    const text = "مَرحبا   بك";
    const { folded, map } = foldWithMap(text);
    expect(folded).toBe("مرحبا بك");
    expect(map).toHaveLength(folded.length);
    expect(text[map[0]]).toBe("م");
    expect(map[1]).toBe(2); // ر (the fatha at 1 is dropped)
    expect(text[map[folded.indexOf("ب", 6)]]).toBe("ب");
  });
});

describe("queryTerms and termForms", () => {
  it("splits, folds, dedupes and caps the terms", () => {
    expect(queryTerms(" أحمد  احمد  إلى ")).toEqual(["احمد", "الي"]);
    expect(queryTerms("a b c d e f g h i j")).toHaveLength(8);
    expect(queryTerms("   ")).toEqual([]);
  });
  it("tries the API's prefixes dropped, never leaving a stem under 3 letters", () => {
    expect(termForms("والمدرسه")).toEqual(["والمدرسه", "مدرسه", "المدرسه"]); // «وال» then «و» are stripped
    expect(termForms("بالبيت")).toEqual(["بالبيت", "بيت", "البيت"]);
    expect(termForms("للبيت")).toEqual(["للبيت", "بيت", "لبيت"]);
    expect(termForms("الي")).toEqual(["الي"]); // «إلى» is not «ال» + a stem
    expect(termForms("وعد")).toEqual(["وعد"]);   // و + عد: the stem has 2 letters
  });
});

describe("highlightRanges / highlightPieces", () => {
  it("marks the match and keeps the original text exactly", () => {
    const text = "موعد الاجتماع غدًا الساعة العاشرة";
    const pieces = highlightPieces(text, "الاجتماع");
    expect(pieces.map((p) => p.text).join("")).toBe(text);
    expect(marked(text, "الاجتماع")).toEqual(["الاجتماع"]);
  });
  it("is alef / ya / ta-marbuta safe in both directions", () => {
    expect(marked("ذهبت إلى المدرسة", "الى")).toEqual(["إلى"]);
    expect(marked("ذهبت الى المدرسه", "إلى")).toEqual(["الى"]);
    expect(marked("ذهبت إلى المدرسة", "مدرسه")).toEqual(["مدرسة"]);
    expect(marked("ذهبت إلى المدرسة", "مدرسة")).toEqual(["مدرسة"]);
    expect(marked("رأيت أحمد", "احمد")).toEqual(["أحمد"]);
    expect(marked("مستشفى الملك", "مستشفي")).toEqual(["مستشفى"]);
  });
  it("covers diacritics and tatweel inside the match and the marks that trail it", () => {
    const text = "قال: مَدْرَسَةٌ كبيرة";
    expect(marked(text, "مدرسة")).toEqual(["مَدْرَسَةٌ"]);
    expect(marked("مــدرســة جديدة", "مدرسة")).toEqual(["مــدرســة"]);
    expect(marked("مدرسةٌ", "مدرسه")).toEqual(["مدرسةٌ"]);
  });
  it("matches across a run of spaces and a multi-word query term by term", () => {
    expect(marked("الاجتماع   مع   سالم", "اجتماع سالم")).toEqual(["اجتماع", "سالم"]);
  });
  it("finds the prefix-stripped stem the way the API expands the query", () => {
    expect(marked("وصلت المدرسة متأخرا", "والمدرسة")).toEqual(["المدرسة"]);
    expect(marked("بالمدرسة", "المدرسة")).toEqual(["المدرسة"]);
  });
  it("marks every occurrence, merges overlaps, and never overlaps itself", () => {
    const r = highlightRanges("قهوة قهوة قهوة", "قهوه");
    expect(r).toHaveLength(3);
    const merged = highlightRanges("اجتماع الاجتماع", "اجتماع الاجتماع");
    for (let i = 1; i < merged.length; i++) expect(merged[i].start).toBeGreaterThanOrEqual(merged[i - 1].end);
  });
  it("Latin text and digits work (case-insensitive)", () => {
    expect(marked("Order #4521 shipped via DHL", "dhl")).toEqual(["DHL"]);
    expect(marked("الطلب رقم ٤٥٢١", "4521")).toEqual(["٤٥٢١"]);
  });
  it("no match, empty query, empty text: one plain piece / no ranges", () => {
    expect(highlightPieces("مرحبا", "غيره")).toEqual([{ text: "مرحبا", match: false }]);
    expect(highlightRanges("مرحبا", "   ")).toEqual([]);
    expect(highlightRanges("", "مرحبا")).toEqual([]);
  });
  it("caps the ranges of a very repetitive snippet", () => {
    expect(highlightRanges("ا ".repeat(100), "ا", 24)).toHaveLength(24);
  });
  it("a surrogate pair (an emoji) next to a match is never cut in half", () => {
    const text = "😀 مدرسة 😀";
    const pieces = highlightPieces(text, "مدرسة");
    expect(pieces.map((p) => p.text).join("")).toBe(text);
    expect(marked(text, "مدرسة")).toEqual(["مدرسة"]);
  });
});
