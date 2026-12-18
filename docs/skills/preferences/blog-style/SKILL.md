---
name: blog-style
description: 个人博客（1zeryu.github.io，Hugo 无主题站点）的写作规范与发布前自检。在撰写或修订 `content/post`（Writing 长文）与 `content/notes`（短笔记）时使用，覆盖栏目路由、frontmatter（已弃用 tags）、代码直贴规范、Hugo Goldmark 脚注格式、配图与本地构建校验。
---

# 技术博客写作规范（blog-style）

撰写或修订 `1zeryu.github.io` 博客文章时，先确认文章定位（Writing 长文 vs. Notes 短笔记），再严格按 [blog-style-guide.md](blog-style-guide.md) 撰写与自检。

## 1. 先定栏目：Writing 还是 Notes

- **Writing 长文（`content/post/<栏目>/<slug>/index.md`，`type: post`）**：深度原理、源码解读、工程实践、踩坑复盘。会被 `/writing/` 页面收录，按 `categories` 与年份筛选，永久链接 `/p/<slug>/`。
  - 常见栏目目录：`LLM`、`model-work`、`technical_musings`、`踩坑`、`算法`、`数学模型`、`生活`、`旅游`。
  - 常用 `categories`：`人工智能`、`技术杂谈`、`bug`、`algorithm`、`随笔`、`生活`、`旅游`（不用 `tags`）。
- **Notes 短笔记（`content/notes/<slug>/index.md`）**：新模型速览、随手实测与体感记录。只用 `title` / `date` / `draft` 三个字段，正文开头写 `参考：[...](...)`，不走 Writing 模板。

## 2. 高频踩坑红线（动手前必看）

1. **禁止写 `tags`**：`config/_default/config.toml` 只启用了 `category = "categories"`，`tags` 已全站弃用。
2. **代码直贴而非只贴文件名**：讲源码实现、架构或评测逻辑时，直接在正文贴出完整的核心代码片段或清晰伪代码（附关键行中文注释），不要只甩一堆文件名或路径链接。
3. **脚注格式（Goldmark + `main.css`）**：
   - `[^id]` 紧贴被修饰词或句末标点前，**不留空格**；连续多个脚注写成 `[^a][^b]`（不加空格），站点 CSS `.post-content sup + sup::before` 会自动补 `,`。
   - **禁止**把 `[^id]` 放进 `**...**` 粗体标题内部；放在句子末尾或名词之后。
   - **禁止**在文末另起 `## 引用` / `## 参考文献` 标题，直接空行后列出 `[^id]: 作者/机构. 标题. [arXiv:ID, 年. ]URL`，按首次出现顺序排列。
4. **本地验证**：写完后在 `1zeryu.github.io` 根目录用 `hugo` 试构建，确认 `/p/<slug>/index.html` 与 `/writing/index.html` 无报错生成。

完整细则与自检清单见：[blog-style-guide.md](blog-style-guide.md)。
