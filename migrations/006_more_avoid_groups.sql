-- 006: в профиле можно исключать и новые группы (app/groups.py): пептиды, антиоксиданты и т.д.
ALTER TABLE user_profiles DROP CONSTRAINT IF EXISTS user_profiles_avoid_groups_check;
ALTER TABLE user_profiles ADD CONSTRAINT user_profiles_avoid_groups_check CHECK (avoid_groups <@ ARRAY[
    'oil','essential_oil','fragrance','alcohol_denat','acid','retinoid','silicone','sulfate',
    'aha','bha','pha','vitamins','antioxidant','vitamin_c','vitamin_e','peptide','ceramide','hyaluronic','centella']);
