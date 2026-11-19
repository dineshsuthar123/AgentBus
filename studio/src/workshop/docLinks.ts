export function docHref(guide = "", anchor = "") {
  return `${import.meta.env.BASE_URL}docs/${guide ? `${guide}/` : ""}${anchor ? `#${anchor}` : ""}`;
}
