// OpenAIFormatter is the real name; OpenAIFOrmatter is a deprecated alias of
// the same class, so old imports and instanceof checks keep working.
import { getFormatter, OpenAIFormatter, OpenAIFOrmatter } from "../src/toolformat/index.js";
import * as root from "../src/index.js";

describe("OpenAIFormatter name", () => {
  it.each(["gpt-4o", "o1-mini", "o3-preview", "GPT-4-turbo"])("getFormatter(%s) is an OpenAIFormatter", (model) => {
    const fmt = getFormatter(model);
    expect(fmt).toBeInstanceOf(OpenAIFormatter);
    expect(fmt.constructor.name).toBe("OpenAIFormatter");
  });

  it("keeps OpenAIFOrmatter as an alias of the same class", () => {
    expect(OpenAIFOrmatter).toBe(OpenAIFormatter);
    expect(getFormatter("gpt-4o")).toBeInstanceOf(OpenAIFOrmatter);
    expect(new OpenAIFOrmatter().modelFamily()).toBe("openai");
  });

  it("exports both names from the package root", () => {
    expect(root.OpenAIFormatter).toBe(OpenAIFormatter);
    expect(root.OpenAIFOrmatter).toBe(OpenAIFormatter);
  });
});
