import * as stylex from '@stylexjs/stylex';

export const background = stylex.defineVars({
  primary: {default: '#FFFFFF', '@media (prefers-color-scheme: dark)': '#2D2B30'},
  secondary: {default: '#F8F8F9', '@media (prefers-color-scheme: dark)': '#232125'},
  tertiary: {default: '#F1F1F2', '@media (prefers-color-scheme: dark)': '#1A191C'},
  overlay: {default: '#FFFFFF', '@media (prefers-color-scheme: dark)': '#38363B'},
  accentVibrant: {default: '#7553FF', '@media (prefers-color-scheme: dark)': '#7553FF'},
  promotionVibrant: {
    default: '#FC5CB4',
    '@media (prefers-color-scheme: dark)': '#FF45A8',
  },
  dangerVibrant: {default: '#FF002B', '@media (prefers-color-scheme: dark)': '#FF002B'},
  warningVibrant: {default: '#FFCE00', '@media (prefers-color-scheme: dark)': '#FFCE00'},
  successVibrant: {default: '#00F261', '@media (prefers-color-scheme: dark)': '#00F261'},
  backdrop: {default: '#00000C40', '@media (prefers-color-scheme: dark)': '#03000D4F'},
  transparentNeutralMuted: {
    default: '#0000120E',
    '@media (prefers-color-scheme: dark)': '#E7DBFF15',
  },
  transparentAccentMuted: {
    default: '#0008F012',
    '@media (prefers-color-scheme: dark)': '#4828B894',
  },
  transparentPromotionMuted: {
    default: '#F000901A',
    '@media (prefers-color-scheme: dark)': '#F800782E',
  },
  transparentDangerMuted: {
    default: '#F828081C',
    '@media (prefers-color-scheme: dark)': '#F8000033',
  },
  transparentWarningMuted: {
    default: '#E0B01030',
    '@media (prefers-color-scheme: dark)': '#E8380029',
  },
  transparentSuccessMuted: {
    default: '#00B8001C',
    '@media (prefers-color-scheme: dark)': '#00F8001F',
  },
});

export const border = stylex.defineVars({
  primary: {default: '#DADADC', '@media (prefers-color-scheme: dark)': '#131215'},
  secondary: {default: '#E6E6E7', '@media (prefers-color-scheme: dark)': '#1A191C'},
  neutralMuted: {default: '#DADADC', '@media (prefers-color-scheme: dark)': '#524F55'},
  neutralModerate: {default: '#BFBFC2', '@media (prefers-color-scheme: dark)': '#8C8397'},
  neutralVibrant: {default: '#A1A0A5', '@media (prefers-color-scheme: dark)': '#B4B1B6'},
  accentMuted: {default: '#D4D3FF', '@media (prefers-color-scheme: dark)': '#4C39A5'},
  accentModerate: {default: '#B7B2FF', '@media (prefers-color-scheme: dark)': '#7553FF'},
  accentVibrant: {default: '#7553FF', '@media (prefers-color-scheme: dark)': '#7553FF'},
  promotionMuted: {default: '#FFC2E3', '@media (prefers-color-scheme: dark)': '#8C1758'},
  promotionModerate: {
    default: '#FF93CE',
    '@media (prefers-color-scheme: dark)': '#C9598E',
  },
  promotionVibrant: {
    default: '#FF70BC',
    '@media (prefers-color-scheme: dark)': '#FF45A8',
  },
  dangerMuted: {default: '#FFC4BD', '@media (prefers-color-scheme: dark)': '#9A0116'},
  dangerModerate: {default: '#FF978F', '@media (prefers-color-scheme: dark)': '#FF002B'},
  dangerVibrant: {default: '#FF002B', '@media (prefers-color-scheme: dark)': '#FF002B'},
  warningMuted: {default: '#F2D88E', '@media (prefers-color-scheme: dark)': '#B47B00'},
  warningModerate: {default: '#EDCA60', '@media (prefers-color-scheme: dark)': '#CA9B00'},
  warningVibrant: {default: '#FFCE00', '@media (prefers-color-scheme: dark)': '#FFCE00'},
  successMuted: {default: '#B5EABB', '@media (prefers-color-scheme: dark)': '#006D00'},
  successModerate: {default: '#7CD88A', '@media (prefers-color-scheme: dark)': '#00A719'},
  successVibrant: {default: '#00F261', '@media (prefers-color-scheme: dark)': '#00F261'},
  onVibrantLight: {default: '#FFFFFF', '@media (prefers-color-scheme: dark)': '#FFFFFF'},
  onVibrantDark: {default: '#000000', '@media (prefers-color-scheme: dark)': '#000000'},
  transparentNeutralMuted: {
    default: '#00000E25',
    '@media (prefers-color-scheme: dark)': '#EFE4FF30',
  },
  transparentNeutralModerate: {
    default: '#00000C40',
    '@media (prefers-color-scheme: dark)': '#ECDDFF97',
  },
  transparentNeutralVibrant: {
    default: '#03000D5F',
    '@media (prefers-color-scheme: dark)': '#ECDDFF97',
  },
  transparentAccentMuted: {
    default: '#1008F82E',
    '@media (prefers-color-scheme: dark)': '#6048D0C9',
  },
  transparentAccentModerate: {
    default: '#1808F84F',
    '@media (prefers-color-scheme: dark)': '#7553FF',
  },
  transparentAccentVibrant: {
    default: '#4010F8B8',
    '@media (prefers-color-scheme: dark)': '#7553FF',
  },
  transparentPromotionMuted: {
    default: '#F840A852',
    '@media (prefers-color-scheme: dark)': '#B80870AB',
  },
  transparentPromotionModerate: {
    default: '#F8089070',
    '@media (prefers-color-scheme: dark)': '#D86098ED',
  },
  transparentPromotionVibrant: {
    default: '#F800888F',
    '@media (prefers-color-scheme: dark)': '#FF45A8',
  },
  transparentDangerMuted: {
    default: '#F8483052',
    '@media (prefers-color-scheme: dark)': '#F000007A',
  },
  transparentDangerModerate: {
    default: '#F8201078',
    '@media (prefers-color-scheme: dark)': '#FF002B',
  },
  transparentDangerVibrant: {
    default: '#FF002B',
    '@media (prefers-color-scheme: dark)': '#FF002B',
  },
  transparentWarningMuted: {
    default: '#E8B8308C',
    '@media (prefers-color-scheme: dark)': '#F8A800BA',
  },
  transparentWarningModerate: {
    default: '#E8B828BD',
    '@media (prefers-color-scheme: dark)': '#F0B800D6',
  },
  transparentWarningVibrant: {
    default: '#FFCE00',
    '@media (prefers-color-scheme: dark)': '#FFCE00',
  },
  transparentSuccessMuted: {
    default: '#00B8104A',
    '@media (prefers-color-scheme: dark)': '#00F8004F',
  },
  transparentSuccessModerate: {
    default: '#10B8288C',
    '@media (prefers-color-scheme: dark)': '#00D820C4',
  },
  transparentSuccessVibrant: {
    default: '#00F261',
    '@media (prefers-color-scheme: dark)': '#00F261',
  },
});

export const content = stylex.defineVars({
  primary: {default: '#2F2E33', '@media (prefers-color-scheme: dark)': '#E6E5E7'},
  secondary: {default: '#69686E', '@media (prefers-color-scheme: dark)': '#B4B1B6'},
  accent: {default: '#653DE9', '@media (prefers-color-scheme: dark)': '#ABA8F8'},
  promotion: {default: '#C8007E', '@media (prefers-color-scheme: dark)': '#EA95B9'},
  danger: {default: '#D50000', '@media (prefers-color-scheme: dark)': '#F6938C'},
  warning: {default: '#A45200', '@media (prefers-color-scheme: dark)': '#FFCE00'},
  success: {default: '#008900', '@media (prefers-color-scheme: dark)': '#5ECE73'},
  disabled: {default: '#86858B', '@media (prefers-color-scheme: dark)': '#939097'},
  headings: {default: '#181225', '@media (prefers-color-scheme: dark)': '#FFFFFF'},
  onVibrantLight: {default: '#FFFFFF', '@media (prefers-color-scheme: dark)': '#FFFFFF'},
  onVibrantDark: {default: '#000000', '@media (prefers-color-scheme: dark)': '#000000'},
});

export const graphics = stylex.defineVars({
  neutralMuted: {default: '#DADADC', '@media (prefers-color-scheme: dark)': '#524F55'},
  neutralModerate: {default: '#BFBFC2', '@media (prefers-color-scheme: dark)': '#8C8397'},
  neutralVibrant: {default: '#78767C', '@media (prefers-color-scheme: dark)': '#A3A0A6'},
  accentMuted: {default: '#D4D3FF', '@media (prefers-color-scheme: dark)': '#4C39A5'},
  accentModerate: {default: '#B7B2FF', '@media (prefers-color-scheme: dark)': '#7553FF'},
  accentVibrant: {default: '#7553FF', '@media (prefers-color-scheme: dark)': '#9A94F1'},
  promotionMuted: {default: '#FFC2E3', '@media (prefers-color-scheme: dark)': '#8C1758'},
  promotionModerate: {
    default: '#FF93CE',
    '@media (prefers-color-scheme: dark)': '#C9598E',
  },
  promotionVibrant: {
    default: '#D9008D',
    '@media (prefers-color-scheme: dark)': '#DF7DA9',
  },
  dangerMuted: {default: '#FFC4BD', '@media (prefers-color-scheme: dark)': '#9A0116'},
  dangerModerate: {default: '#FF978F', '@media (prefers-color-scheme: dark)': '#FF002B'},
  dangerVibrant: {default: '#FF002B', '@media (prefers-color-scheme: dark)': '#ED7B74'},
  warningMuted: {default: '#F2D88E', '@media (prefers-color-scheme: dark)': '#B47B00'},
  warningModerate: {default: '#EDCA60', '@media (prefers-color-scheme: dark)': '#CA9B00'},
  warningVibrant: {default: '#D59600', '@media (prefers-color-scheme: dark)': '#FFCE00'},
  successMuted: {default: '#B5EABB', '@media (prefers-color-scheme: dark)': '#006D00'},
  successModerate: {default: '#7CD88A', '@media (prefers-color-scheme: dark)': '#00A719'},
  successVibrant: {default: '#009800', '@media (prefers-color-scheme: dark)': '#5ECE73'},
});

export const space = stylex.defineVars({
  '0': '0px',
  '2xl': '24px',
  '2xs': '2px',
  '3xl': '32px',
  lg: '12px',
  md: '8px',
  sm: '6px',
  xl: '16px',
  xs: '4px',
});

export const radius = stylex.defineVars({
  '0': '0px',
  '2xl': '16px',
  '2xs': '3px',
  full: '999px',
  lg: '8px',
  md: '6px',
  sm: '5px',
  xl: '12px',
  xs: '4px',
});

export const fontSize = stylex.defineVars({
  '2xl': '24px',
  '3xl': '32px',
  '4xl': '40px',
  lg: '16px',
  md: '14px',
  sm: '12px',
  xl: '20px',
  xs: '11px',
});

export const fontWeight = stylex.defineVars({
  regular: '400',
  medium: '500',
});

export const fontFamily = stylex.defineVars({
  mono: "'Roboto Mono', 'scraps-fallback-mono', Monaco, Consolas, 'Courier New', monospace",
  sans: "Rubik, 'scraps-fallback-sans', 'Avenir Next', sans-serif",
});

export const lineHeight = stylex.defineVars({
  comfortable: '1.4',
  compressed: '1',
  default: '1.2',
  fixed: '1rem',
});
