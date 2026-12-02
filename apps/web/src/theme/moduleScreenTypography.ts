import type { SxProps, Theme } from "@mui/material/styles";

/** Shared face for syllabus, homework, notices, and the photo/video gallery. */
export const MODULE_FONT_FAMILY = '"Nunito", "Segoe UI", system-ui, sans-serif';

/** Default copy on those screens. Bold unread text keeps the original primary color. */
export const MODULE_TEXT_COLOR = "#3D4F66";

export type ModuleTextStyle = {
  fontFamily: string;
  fontWeight: number;
  fontStyle: "normal" | "italic";
  color: string;
};

export function moduleTextStyle(unread: boolean): ModuleTextStyle {
  if (unread) {
    return {
      fontFamily: MODULE_FONT_FAMILY,
      fontWeight: 700,
      fontStyle: "italic",
      color: "text.primary",
    };
  }
  return {
    fontFamily: MODULE_FONT_FAMILY,
    fontWeight: 600,
    fontStyle: "normal",
    color: MODULE_TEXT_COLOR,
  };
}

/** Applies the shared face to page text, tables, and form fields without replacing status or error colors. */
export const moduleScreenSx: SxProps<Theme> = {
  fontFamily: MODULE_FONT_FAMILY,
  color: MODULE_TEXT_COLOR,
  "& .MuiTypography-root, & .MuiLink-root, & .MuiButton-root, & .MuiTab-root, & .MuiChip-root, & .MuiMenuItem-root, & .MuiFormLabel-root, & .MuiInputLabel-root, & .MuiInputBase-root, & .MuiTableCell-root":
    {
      fontFamily: MODULE_FONT_FAMILY,
    },
  "& .MuiInputBase-input": {
    fontFamily: MODULE_FONT_FAMILY,
    color: MODULE_TEXT_COLOR,
  },
  "& .MuiInputBase-input.Mui-disabled": {
    color: "rgba(0, 0, 0, 0.38)",
  },
  "& .MuiInputLabel-root:not(.Mui-error):not(.Mui-focused), & .MuiFormLabel-root:not(.Mui-error):not(.Mui-focused)":
    {
      color: MODULE_TEXT_COLOR,
    },
};
